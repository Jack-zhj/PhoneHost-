package com.phonehost.remote;

import android.app.Activity;
import android.app.ActivityManager;
import android.app.AlertDialog;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothSocket;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkInfo;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.Surface;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;

/**
 * 手机控制电脑 —— 原生外壳：
 *   1. 通过蓝牙 RFCOMM / Wi-Fi 找到电脑上的 PhoneHost 服务
 *   2. 自动用 WebView 打开电脑端页面，隐藏地址栏/全屏/保持常亮
 *   3. 返回键自动退出（长按退出整个 App）
 *
 * 页面本身（显示/手势/旋转/铺满）来自电脑端的 / 页面，这里只负责连接与壳层体验。
 */
public class MainActivity extends Activity {

    private static final int REQ_PERM = 100;
    private static final String SPP_UUID = "00001101-0000-1000-8000-00805F9B34FB";
    // 与电脑端 BluetoothServer 保持一致的私有 UUID（同时写入 SDP，可按 UUID 查找通道）
    private static final String CUSTOM_UUID = "7a11c5e0-9d3e-4b2f-8f6a-2c5d1e7b9a01";

    private FrameLayout root;
    private WebView webView;
    private LinearLayout connectPanel;
    private TextView statusView;
    private LinearLayout listBox;
    private Button scanBtn;

    private final Handler handler = new Handler(Looper.getMainLooper());

    private static final int MODE_IDLE = 0;
    private static final int MODE_BT = 1;
    private static final int MODE_WIFI = 2;

    private int mode = MODE_IDLE;
    private boolean searching = false;    // Wi-Fi 局域网扫描中（后台线程）
    private String hostUrl = "";          // Wi-Fi 学到的页面地址
    private BluetoothSocket btSocket;
    private InputStream btIn;
    private OutputStream btOut;
    private Thread btReadThread;
    private boolean btRunning = false;
    private BtTunnel btTunnel;
    private String lastBtAddr = "";   // 上次成功连接的蓝牙设备地址（优先连接，加快首次画面）
    private int lastBtChannel = 0;    // 上次成功连上的 RFCOMM 通道（重连时优先尝试，最快恢复）
    private volatile int pendingChannel = 0;   // connectChannel() 最近一次成功所用的通道号（0=按 UUID 连上，未知）
    private boolean btReconnecting = false;
    private volatile boolean userDiscovery = false;   // 用户正在「搜索附近蓝牙」：期间暂停自动连接，避免打断搜索
    private int btReconnectTries = 0;
    private volatile int btGen = 0;   // 重连代际：每次手动连接/新重连递增，作废旧的重连线程
    private TextView btBanner;        // 蓝牙中断时的顶部小提示条（不遮挡电脑画面）

    private BroadcastReceiver btReceiver;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // 全屏沉浸
        requestWindowFeature(Window.FEATURE_NO_TITLE);
        getWindow().setFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON,
                WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            getWindow().getAttributes().layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
        }
        getWindow().setStatusBarColor(Color.TRANSPARENT);
        getWindow().setNavigationBarColor(Color.TRANSPARENT);
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION);
        // 连接后系统栏一露头（例如贴边下拉被系统通知栏抢了一步）就立即收回，保持画面全屏
        getWindow().getDecorView().setOnSystemUiVisibilityChangeListener(visibility -> {
            if (mode != MODE_IDLE && (visibility & View.SYSTEM_UI_FLAG_FULLSCREEN) == 0) {
                handler.postDelayed(this::hideSystemBars, 40);
            }
        });

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#070a0f"));
        setContentView(root);

        // WebView 放在底层
        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#070a0f"));
        root.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setMediaPlaybackRequiresUserGesture(false);
        ws.setUseWideViewPort(true);
        ws.setLoadWithOverviewMode(true);
        ws.setSupportZoom(false);
        ws.setBuiltInZoomControls(false);
        ws.setDisplayZoomControls(false);
        ws.setCacheMode(WebSettings.LOAD_NO_CACHE);
        ws.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        ws.setTextZoom(100);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            ws.setSafeBrowsingEnabled(false);
        }
        webView.setOverScrollMode(View.OVER_SCROLL_NEVER);
        webView.setVerticalScrollBarEnabled(false);
        webView.setHorizontalScrollBarEnabled(false);
        // Android 10+ 手势导航：把屏幕顶部条带排除在系统手势之外，避免从顶部下拉工具栏时被系统下拉通知栏抢走
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            final int exclH = dp(52);
            webView.addOnLayoutChangeListener((v, l, t, r, b, ol, ot, or, ob) -> {
                int w = v.getWidth(), h = v.getHeight();
                if (w > 0 && h > 0) {
                    v.setSystemGestureExclusionRects(java.util.Collections.singletonList(
                            new android.graphics.Rect(0, 0, w, Math.min(exclH, h))));
                }
            });
        }
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                // 页面加载完成：只要已经连上（无论 Wi-Fi 还是蓝牙），就把连接面板彻底移开并进入沉浸全屏
                if (mode != MODE_IDLE) {
                    dismissConnectPanel();
                    hideSystemBars();
                }
            }
        });
        webView.setWebChromeClient(new WebChromeClient());
        webView.addJavascriptInterface(new Bridge(), "phonehost");

        // 连接引导面板（叠在 WebView 上，连上后隐藏）
        buildConnectPanel();
        root.addView(connectPanel, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        // 蓝牙断线时的顶部小提示条：只占顶部一小条，不再用整屏面板盖住电脑画面
        btBanner = new TextView(this);
        btBanner.setText("蓝牙连接中断，正在自动重连…（点此打开连接页）");
        btBanner.setTextColor(Color.WHITE);
        btBanner.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        btBanner.setGravity(Gravity.CENTER);
        btBanner.setBackgroundColor(Color.parseColor("#D91E2632"));
        btBanner.setPadding(dp(14), dp(8), dp(14), dp(8));
        btBanner.setVisibility(View.GONE);
        FrameLayout.LayoutParams bn = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        bn.topMargin = dp(8);
        root.addView(btBanner, bn);
        btBanner.setOnClickListener(v -> {
            btReconnecting = false;
            if (btBanner != null) btBanner.setVisibility(View.GONE);
            showConnectPanel();
        });

        // 权限（Android 12+ 蓝牙权限；搜索附近设备在部分机型还需要定位权限，一并申请）
        List<String> need = new ArrayList<>();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (checkSelfPermission(android.Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED)
                need.add(android.Manifest.permission.BLUETOOTH_CONNECT);
            if (checkSelfPermission(android.Manifest.permission.BLUETOOTH_SCAN) != PackageManager.PERMISSION_GRANTED)
                need.add(android.Manifest.permission.BLUETOOTH_SCAN);
        }
        if (checkSelfPermission(android.Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED)
            need.add(android.Manifest.permission.ACCESS_FINE_LOCATION);
        if (!need.isEmpty()) requestPermissions(need.toArray(new String[0]), REQ_PERM);

        registerBtReceiver();
        handler.postDelayed(this::autoStart, 500);
    }

    // ------------------------------------------------------------------ 引导面板（深色玻璃风）
    private int dp(int v) {
        return (int) TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics());
    }

    private void buildConnectPanel() {
        connectPanel = new LinearLayout(this);
        connectPanel.setOrientation(LinearLayout.VERTICAL);
        connectPanel.setBackgroundColor(Color.parseColor("#F0070A0F"));
        connectPanel.setPadding(dp(22), dp(56), dp(22), dp(22));
        connectPanel.setGravity(Gravity.TOP);

        TextView title = new TextView(this);
        title.setText("手机控制电脑");
        title.setTextColor(Color.WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 26);
        title.setTypeface(Typeface.create("sans-serif", Typeface.BOLD));
        connectPanel.addView(title);

        TextView sub = new TextView(this);
        sub.setText("同一 Wi-Fi 自动发现 · 蓝牙直连 · 连上自动全屏");
        sub.setTextColor(Color.parseColor("#8b98a9"));
        sub.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        LinearLayout.LayoutParams sp = new LinearLayout.LayoutParams(-1, -2);
        sp.topMargin = dp(6);
        connectPanel.addView(sub, sp);

        statusView = new TextView(this);
        statusView.setText("正在寻找电脑…");
        statusView.setTextColor(Color.parseColor("#7fb0ff"));
        statusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        LinearLayout.LayoutParams stp = new LinearLayout.LayoutParams(-1, -2);
        stp.topMargin = dp(16);
        connectPanel.addView(statusView, stp);

        // 手动输入地址
        EditText addrEdit = new EditText(this);
        addrEdit.setHint("输入电脑地址，如 192.168.1.4:8765 或粘贴公网地址");
        addrEdit.setHintTextColor(Color.parseColor("#4d5866"));
        addrEdit.setTextColor(Color.WHITE);
        addrEdit.setBackgroundColor(Color.parseColor("#141c26"));
        addrEdit.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        addrEdit.setPadding(dp(12), dp(10), dp(12), dp(10));
        LinearLayout.LayoutParams ep = new LinearLayout.LayoutParams(-1, -2);
        ep.topMargin = dp(14);
        connectPanel.addView(addrEdit, ep);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams rp = new LinearLayout.LayoutParams(-1, -2);
        rp.topMargin = dp(10);
        connectPanel.addView(row, rp);

        Button go = new Button(this);
        go.setCompoundDrawablesWithIntrinsicBounds(0, 0, 0, 0);
        go.setText("连接地址");
        go.setAllCaps(false);
        go.setTextColor(Color.WHITE);
        go.setBackgroundColor(Color.parseColor("#3b82f6"));
        go.setOnClickListener(v -> {
            String s = addrEdit.getText().toString().trim();
            if (s.isEmpty()) return;
            // 输入的是电脑蓝牙地址（如 90:78:41:92:E1:E4）→ 直接按 MAC 连接蓝牙，无需搜索
            if (looksLikeBtMac(s)) connectBtAddress(s);
            else connectWifi(s);
        });
        row.addView(go, new LinearLayout.LayoutParams(dp(120), dp(44)));

        scanBtn = new Button(this);
        scanBtn.setText("搜索附近蓝牙");
        scanBtn.setAllCaps(false);
        scanBtn.setTextColor(Color.parseColor("#dbe3ec"));
        scanBtn.setBackgroundColor(Color.parseColor("#1e2632"));
        scanBtn.setOnClickListener(v -> { if (scanBtn.isEnabled()) startBtDiscovery(); });
        LinearLayout.LayoutParams sp2 = new LinearLayout.LayoutParams(-1, dp(44));
        sp2.leftMargin = dp(8);
        row.addView(scanBtn, sp2);

        TextView btHint = new TextView(this);
        btHint.setText("蓝牙：手机与电脑在系统设置里配对后，这里会列出已配对设备，点一下即可连接。\n换了电脑搜不到时：在上面地址栏直接输入电脑屏幕显示的蓝牙地址（形如 90:78:41:92:E1:E4），点「连接地址」即可直连。");
        btHint.setTextColor(Color.parseColor("#6b7788"));
        btHint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        LinearLayout.LayoutParams bp = new LinearLayout.LayoutParams(-1, -2);
        bp.topMargin = dp(18);
        connectPanel.addView(btHint, bp);

        listBox = new LinearLayout(this);
        listBox.setOrientation(LinearLayout.VERTICAL);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = dp(8);
        connectPanel.addView(listBox, lp);
    }

    // ------------------------------------------------------------------ 自动流程
    private void autoStart() {
        if (mode != MODE_IDLE) return;
        // 1. 局域网自动发现（高延迟 Wi-Fi 下最多约 2.6s）
        connectWifi("");
        // 2. 等 Wi-Fi 发现结束还没有连上，再尝试蓝牙已配对设备（避免抢占 Wi-Fi 连接）
        waitWifiThenBt(1200, 0);
    }

    private void waitWifiThenBt(long delay, int tries) {
        handler.postDelayed(() -> {
            if (mode != MODE_IDLE) return;
            if (searching && tries < 12) {
                waitWifiThenBt(400, tries + 1);
                return;
            }
            if (mode == MODE_IDLE) scanBluetooth();
        }, delay);
    }

    private void setStatus(String s) {
        handler.post(() -> {
            if (statusView != null) statusView.setText(s);
        });
    }

    // ------------------------------------------------------------------ Wi-Fi 发现
    private void connectWifi(String manual) {
        if (mode != MODE_IDLE) return;
        String base = manual == null ? "" : manual.trim();
        if (!base.isEmpty()) {
            if (!base.startsWith("http://") && !base.startsWith("https://")) base = "http://" + base;
            // 地址已带查询参数（如公网地址的 ?k=令牌）时不要破坏它；只有纯地址才补 /
            int q = base.indexOf('?');
            String path = q >= 0 ? base.substring(0, q) : base;
            if (!path.endsWith("/") && !path.endsWith("index.html")) {
                base = path + "/" + (q >= 0 ? base.substring(q) : "");
            }
            mode = MODE_WIFI;
            hostUrl = base;
            setStatus("连接中：" + base);
            loadUrl(base);
            return;
        }
        // 自动发现：全部放到后台线程，绝不在主线程做 Socket 连接
        if (searching) return;
        searching = true;
        setStatus("正在同一 Wi-Fi 下寻找电脑…");
        new Thread(() -> {
            String found = discoverOnWifi();
            searching = false;
            if (found.isEmpty()) {
                setStatus("同一 Wi-Fi 下未发现电脑，尝试蓝牙连接…");
                return;
            }
            if (mode != MODE_IDLE) return;
            mode = MODE_WIFI;
            hostUrl = found;
            setStatus("已发现电脑：" + found);
            loadUrl(found);
        }, "wifi-discover").start();
    }

    /** 扫描：并发探测局域网段内 8765 端口，整个扫描约 300~500ms 结束（后台线程调用） */
    private String discoverOnWifi() {
        if (!hasNetwork()) return "";
        String ip = localWifiIp();
        if (ip.isEmpty()) return "";
        String prefix = ip.substring(0, ip.lastIndexOf('.') + 1);
        final java.util.concurrent.atomic.AtomicReference<String> found =
                new java.util.concurrent.atomic.AtomicReference<>("");
        java.util.concurrent.ExecutorService pool = java.util.concurrent.Executors.newFixedThreadPool(24);
        // 优先顺序：常见的小尾号先探（.4 开发机 / .1 路由 / .2 .3 .5）
        int[] first = {4, 1, 2, 3, 5};
        for (int k : first) {
            final int kk = k;
            pool.submit(() -> probeHost(prefix + kk, found));
        }
        for (int i = 6; i <= 100 && found.get().isEmpty(); i++) {
            final int kk = i;
            pool.submit(() -> probeHost(prefix + kk, found));
        }
        pool.shutdown();
        try {
            // 高延迟 Wi-Fi（实测 RTT 可达 150ms）下给足时间，别误判成“没找到电脑”
            pool.awaitTermination(2600, java.util.concurrent.TimeUnit.MILLISECONDS);
        } catch (InterruptedException ignored) {
        }
        pool.shutdownNow();
        return found.get();
    }

    private void probeHost(String host, java.util.concurrent.atomic.AtomicReference<String> found) {
        if (!found.get().isEmpty()) return;
        try (Socket s = new Socket()) {
            // 高延迟 Wi-Fi：建连 500ms、读响应 900ms，避免 RTT 150ms 时误判失败
            s.connect(new InetSocketAddress(host, 8765), 500);
            // 简单确认是 PhoneHost 服务（HTTP GET / 的响应头含 text/html）
            s.setSoTimeout(900);
            OutputStream out = s.getOutputStream();
            out.write(("GET / HTTP/1.0\r\nHost: " + host + "\r\n\r\n").getBytes(StandardCharsets.UTF_8));
            out.flush();
            InputStream in = s.getInputStream();
            byte[] head = new byte[96];
            int n = in.read(head);
            if (n > 0) {
                String h = new String(head, 0, n, StandardCharsets.ISO_8859_1);
                if (h.contains("200") && h.toLowerCase().contains("text/html")) {
                    found.compareAndSet("", "http://" + host + ":8765/");
                }
            }
        } catch (Exception ignored) {
        }
    }

    private boolean hasNetwork() {
        ConnectivityManager cm = (ConnectivityManager) getSystemService(CONNECTIVITY_SERVICE);
        if (cm == null) return false;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            Network n = cm.getActiveNetwork();
            if (n == null) return false;
            NetworkCapabilities nc = cm.getNetworkCapabilities(n);
            if (nc == null) return false;
            if (!nc.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) return false;
            return nc.hasTransport(NetworkCapabilities.TRANSPORT_WIFI);
        } else {
            NetworkInfo ni = cm.getActiveNetworkInfo();
            return ni != null && ni.isConnected() && ni.getType() == ConnectivityManager.TYPE_WIFI;
        }
    }

    private String localWifiIp() {
        try {
            List<java.net.NetworkInterface> ifs = java.util.Collections.list(java.net.NetworkInterface.getNetworkInterfaces());
            for (java.net.NetworkInterface nif : ifs) {
                if (!nif.isUp() || nif.isLoopback()) continue;
                String name = nif.getName();
                if (!name.startsWith("wlan") && !name.startsWith("eth") && !name.startsWith("wifi")) continue;
                List<java.net.InetAddress> addrs = java.util.Collections.list(nif.getInetAddresses());
                for (java.net.InetAddress a : addrs) {
                    if (a instanceof java.net.Inet4Address) {
                        String h = a.getHostAddress();
                        if (h != null && !h.startsWith("127.")) return h;
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return "";
    }

    private void loadUrl(String url) {
        handler.post(() -> {
            dismissConnectPanel();
            webView.setVisibility(View.VISIBLE);
            webView.loadUrl(url);
        });
    }

    /** 连接成功后把连接面板从视图树里摘掉（不只是 GONE），避免任何路径再把它浮到画面上 */
    private void dismissConnectPanel() {
        handler.post(() -> {
            if (connectPanel != null) {
                connectPanel.setVisibility(View.GONE);
                connectPanel.setClickable(false);
                connectPanel.setFocusable(false);
                if (connectPanel.getParent() != null) {
                    ((ViewGroup) connectPanel.getParent()).removeView(connectPanel);
                }
            }
            if (webView != null) webView.setVisibility(View.VISIBLE);
        });
    }

    /** 断线后重新把连接面板放回画面（仅在未连接状态） */
    private void showConnectPanel() {
        handler.post(() -> {
            if (mode != MODE_IDLE) return;
            if (connectPanel != null && connectPanel.getParent() == null && root != null) {
                connectPanel.setClickable(true);
                connectPanel.setFocusable(true);
                connectPanel.setVisibility(View.VISIBLE);
                root.addView(connectPanel, new FrameLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
            } else if (connectPanel != null) {
                connectPanel.setVisibility(View.VISIBLE);
            }
        });
    }

    // ------------------------------------------------------------------ 蓝牙
    private void registerBtReceiver() {
        btReceiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                String action = intent.getAction();
                if (BluetoothDevice.ACTION_FOUND.equals(action)) {
                    BluetoothDevice d = intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE);
                    if (d == null) return;
                    // 只列出有名字的设备（电脑/手机/电脑蓝牙名），且尚未配对
                    String nm = null;
                    try { nm = d.getName(); } catch (Exception ignored) {}
                    String addr = "";
                    try { addr = d.getAddress(); } catch (Exception ignored) {}
                    if (nm == null || nm.trim().isEmpty()) {
                        // 极少数电脑广播不带名称：若正好是上次/手动记录的电脑地址也列出，方便点一下连接
                        if (addr != null && !addr.isEmpty() && addr.equalsIgnoreCase(lastBtAddr)) {
                            addDiscoveredRow(d, "上次的电脑");
                        }
                        return;
                    }
                    if (d.getBondState() == BluetoothDevice.BOND_BONDED) return;
                    addDiscoveredRow(d, nm);
                } else if (BluetoothDevice.ACTION_BOND_STATE_CHANGED.equals(action)) {
                    BluetoothDevice d = intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE);
                    int st = intent.getIntExtra(BluetoothDevice.EXTRA_BOND_STATE, -1);
                    if (d != null && st == BluetoothDevice.BOND_BONDED && mode == MODE_IDLE) {
                        setStatus("已配对：" + safeName(d) + "，正在连接…");
                        connectBt(d);
                    }
                } else if (BluetoothAdapter.ACTION_DISCOVERY_FINISHED.equals(action)) {
                    boolean wasUserSearch = userDiscovery;
                    userDiscovery = false;
                    handler.post(() -> {
                        if (scanBtn != null) scanBtn.setEnabled(true);
                        // 只有用户主动搜索且一个设备都没搜到才报「未搜索到电脑」；自动连接被打断的情形不误导
                        if (wasUserSearch && mode == MODE_IDLE && listBox != null && listBox.getChildCount() == 0) {
                            setStatus("未搜索到电脑：请确认电脑端已启动服务并勾选「蓝牙直连」；"
                                    + "若电脑是 Win11，请把 设置→蓝牙和其他设备→设备→蓝牙设备发现 改为「高级」；"
                                    + "也可在地址栏输入电脑屏幕显示的蓝牙地址（如 90:78:41:92:E1:E4）直接连接");
                        }
                    });
                }
            }
        };
        IntentFilter f = new IntentFilter();
        f.addAction(BluetoothDevice.ACTION_FOUND);
        f.addAction(BluetoothDevice.ACTION_BOND_STATE_CHANGED);
        f.addAction(BluetoothAdapter.ACTION_DISCOVERY_FINISHED);
        registerReceiver(btReceiver, f);
    }

    /** 搜索到的未配对设备：点击后发起配对（系统弹窗确认），配对成功会自动连接 */
    private void addDiscoveredRow(BluetoothDevice d, String name) {
        handler.post(() -> {
            if (listBox == null) return;
            // 去重
            String addr = "";
            try { addr = d.getAddress(); } catch (Exception ignored) {}
            if (addr.isEmpty() || listBox.findViewWithTag(addr) != null) return;
            Button b = new Button(this);
            b.setTag(addr);
            b.setText("配对并连接 " + name + "  (" + addr + ")");
            b.setAllCaps(false);
            b.setTextColor(Color.WHITE);
            b.setBackgroundColor(Color.parseColor("#26324a"));
            b.setOnClickListener(v -> {
                try {
                    setStatus("正在配对 " + name + "…请在手机弹出的提示中点「配对」");
                    if (d.getBondState() == BluetoothDevice.BOND_BONDED) {
                        connectBt(d);
                    } else {
                        d.createBond();
                    }
                } catch (Exception e) {
                    setStatus("发起配对失败：" + e.getClass().getSimpleName());
                }
            });
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(46));
            lp.topMargin = dp(8);
            listBox.addView(b, lp);
        });
    }

    /** 判断输入是否像蓝牙 MAC 地址（AA:BB:CC:DD:EE:FF 或 AA-BB-...） */
    private boolean looksLikeBtMac(String s) {
        if (s == null) return false;
        String t = s.trim();
        return t.matches("(?i)^[0-9a-f]{2}([:\\-][0-9a-f]{2}){5}$");
    }

    /** 直接按 MAC 地址连接电脑蓝牙（换电脑 / 搜不到时手动兜底；不需要先搜索或配对） */
    private void connectBtAddress(String mac) {
        BluetoothAdapter adapter = getAdapter();
        if (adapter == null) { setStatus("此设备没有蓝牙适配器"); return; }
        if (!hasBtPermission()) {
            requestBtPermission();
            setStatus("需要蓝牙权限：请在弹窗中点「允许」");
            return;
        }
        if (!adapter.isEnabled()) {
            setStatus("蓝牙未开启，请先打开手机蓝牙");
            return;
        }
        try {
            if (adapter.isDiscovering()) adapter.cancelDiscovery();
            // 正在自动连接/重连时先取消，避免和手动连接抢通道
            btGen++;
            btReconnecting = false;
            handler.removeCallbacksAndMessages(null);
            if (btBanner != null) btBanner.setVisibility(View.GONE);
            BluetoothDevice d = adapter.getRemoteDevice(mac.trim().toUpperCase().replace('-', ':'));
            // 旧电脑地址与此不同：断开旧记录，直接连新电脑
            setStatus("正在连接蓝牙设备 " + mac + "（若未配对请先在手机系统蓝牙里配对电脑）…");
            connectBt(d);
        } catch (Exception e) {
            setStatus("蓝牙地址无效：" + mac + "（应为 AA:BB:CC:DD:EE:FF）");
        }
    }

    private void scanBluetooth() {
        // 已经通过 Wi-Fi 或蓝牙连上时绝不能再弹出连接面板（否则会把电脑画面盖住）
        if (mode != MODE_IDLE) return;
        // 用户正在主动「搜索附近蓝牙」时，自动连接不能抢蓝牙栈（会打断/取消搜索，导致搜不到电脑）
        if (userDiscovery) return;
        BluetoothAdapter adapter = getAdapter();
        if (adapter == null) {
            setStatus("此设备没有蓝牙适配器");
            return;
        }
        if (!hasBtPermission()) {
            requestBtPermission();
            setStatus("需要蓝牙权限：请在弹窗中点「允许」");
            return;
        }
        if (!adapter.isEnabled()) {
            setStatus("蓝牙未开启，正在请求开启…");
            try {
                Intent en = new Intent(BluetoothAdapter.ACTION_REQUEST_ENABLE);
                startActivityForResult(en, 101);
            } catch (Exception e) {
                setStatus("蓝牙未开启：请到系统设置里打开蓝牙");
            }
            return;
        }
        try {
            java.util.Set<BluetoothDevice> bonded = adapter.getBondedDevices();
            final List<BluetoothDevice> list = bonded == null ? new ArrayList<>() : new ArrayList<>(bonded);
            // 整个列表刷新放在同一个主线程任务里，避免 removeAllViews 把刚加的按钮清掉
            handler.post(() -> {
                if (mode != MODE_IDLE || userDiscovery) return;
                listBox.removeAllViews();
                connectPanel.setVisibility(View.VISIBLE);
                for (BluetoothDevice d : list) {
                    addBtDeviceRow(d);
                }
            });
            if (list.isEmpty()) {
                setStatus("没有已配对的蓝牙设备：点「搜索附近蓝牙」找到电脑后点一下即可配对连接");
            } else if (mode == MODE_IDLE) {
                // 找到上次成功连接过的设备 → 只连它，最快出画面
                BluetoothDevice last = null;
                try {
                    String prev = getSharedPreferences("phonehost", MODE_PRIVATE).getString("last_bt_addr", "");
                    lastBtAddr = prev == null ? "" : prev;
                    for (BluetoothDevice d : list) {
                        String a = "";
                        try { a = d.getAddress(); } catch (Exception ignored) {}
                        if (a.equals(lastBtAddr)) { last = d; break; }
                    }
                } catch (Exception ignored) {}
                final int gen = btGen;
                if (last != null) {
                    BluetoothDevice fl = last;
                    setStatus("正在通过蓝牙连接上次的设备…");
                    new Thread(() -> {
                        if (userDiscovery || gen != btGen || mode != MODE_IDLE) return;
                        BluetoothSocket s = connectChannel(fl);
                        // 用户已点「搜索附近蓝牙」/手动连接：立刻放弃自动连接，绝不再占蓝牙栈
                        if (userDiscovery || gen != btGen || mode != MODE_IDLE) {
                            if (s != null) { try { s.close(); } catch (Exception ignored) {} }
                            return;
                        }
                        if (s == null) {
                            // 上次设备（旧电脑）连不上 → 再尝试其他已配对设备
                            setStatus("正在尝试其他已配对设备…");
                            for (BluetoothDevice d : list) {
                                if (d == fl || userDiscovery || gen != btGen || mode != MODE_IDLE) break;
                                BluetoothSocket s2 = connectChannel(d);
                                if (s2 != null) { onBtConnected(d, s2); return; }
                            }
                            if (mode == MODE_IDLE && !userDiscovery && gen == btGen) {
                                setStatus("蓝牙自动连接未成功：请点「搜索附近蓝牙」找电脑，或直接在地址栏输入电脑屏幕显示的蓝牙地址后点「连接地址」");
                            }
                            return;
                        }
                        onBtConnected(fl, s);
                    }, "bt-connect-last").start();
                } else {
                    // 没有历史记录：并发尝试所有已配对设备（谁先连上算谁）
                    setStatus("正在尝试蓝牙连接已配对设备…");
                    for (BluetoothDevice d : list) {
                        new Thread(() -> {
                            if (userDiscovery || gen != btGen || mode != MODE_IDLE) return;
                            BluetoothSocket s = connectChannel(d);
                            if (userDiscovery || gen != btGen || mode != MODE_IDLE) {
                                if (s != null) { try { s.close(); } catch (Exception ignored) {} }
                                return;
                            }
                            if (s == null) return;
                            onBtConnected(d, s);
                        }, "bt-connect").start();
                    }
                }
            }
        } catch (SecurityException se) {
            setStatus("缺少蓝牙权限，无法读取已配对设备");
        }
    }

    /** 主动搜索附近蓝牙设备（需要 BLUETOOTH_SCAN + 定位权限）。找到电脑后点一下配对连接。 */
    private void startBtDiscovery() {
        BluetoothAdapter adapter = getAdapter();
        if (adapter == null) { setStatus("此设备没有蓝牙适配器"); return; }
        if (!hasBtPermission()) {
            requestBtPermission();
            setStatus("需要蓝牙权限：请在弹窗中点「允许」");
            return;
        }
        if (!adapter.isEnabled()) {
            setStatus("蓝牙未开启，请先打开蓝牙");
            return;
        }
        try {
            if (adapter.isDiscovering()) adapter.cancelDiscovery();
            // 搜索前先停掉自动连接/重连：旧版自动连接「上次的旧电脑」一直占着后台线程和蓝牙栈，
            // 换电脑后既连不上旧电脑又打断搜索，导致永远搜不到新电脑
            btGen++;
            btReconnecting = false;
            handler.removeCallbacksAndMessages(null);
            userDiscovery = true;
            listBox.removeAllViews();
            if (scanBtn != null) scanBtn.setEnabled(false);
            boolean ok = adapter.startDiscovery();
            if (ok) {
                setStatus("正在搜索附近蓝牙设备…（约 12 秒；电脑需在桌面端启动服务并勾选「蓝牙直连」）");
                handler.postDelayed(() -> {
                    // 搜索按钮兜底恢复：即使没收到 DISCOVERY_FINISHED，也不能让按钮永远禁用/状态卡住
                    if (scanBtn != null) scanBtn.setEnabled(true);
                    if (userDiscovery && mode == MODE_IDLE) {
                        // 搜索确实还在进行、也什么都没找到 —— 给出排查提示
                        if (listBox != null && listBox.getChildCount() == 0) {
                            setStatus("未搜索到电脑：请确认电脑端已启动服务并勾选「蓝牙直连」；"
                                    + "若电脑是 Win11，请把 设置→蓝牙和其他设备→设备→蓝牙设备发现 改为「高级」；"
                                    + "也可在地址栏输入电脑屏幕显示的蓝牙地址（如 90:78:41:92:E1:E4）直接连接");
                        }
                    }
                }, 12000);
            } else {
                userDiscovery = false;
                if (scanBtn != null) scanBtn.setEnabled(true);
                setStatus("搜索蓝牙失败，请确认已授予「附近的设备」权限");
            }
        } catch (Exception e) {
            userDiscovery = false;
            if (scanBtn != null) scanBtn.setEnabled(true);
            setStatus("搜索蓝牙失败：" + e.getClass().getSimpleName());
        }
    }

    private synchronized void onBtConnected(BluetoothDevice device, BluetoothSocket sock) {
        btGen++;
        // 已经通过 Wi-Fi（或别的蓝牙）连上了：关掉多余的 socket，绝不再切回/覆盖画面
        if (mode != MODE_IDLE) {
            try { sock.close(); } catch (Exception ignored) {}
            return;
        }
        mode = MODE_BT;
        btSocket = sock;
        try {
            btIn = sock.getInputStream();
            btOut = sock.getOutputStream();
        } catch (Exception e) {
            mode = MODE_IDLE;
            return;
        }
        // 在手机本地起代理端口，所有 HTTP/WebSocket 数据经蓝牙隧道转发到电脑端
        try {
            final BluetoothDevice fdev = device;
            btTunnel = new BtTunnel(sock, reason -> onBtTunnelClosed(fdev, reason));
            btTunnel.start();
        } catch (Exception e) {
            mode = MODE_IDLE;
            setStatus("蓝牙隧道启动失败：" + e.getClass().getSimpleName());
            return;
        }
        try {
            lastBtAddr = device.getAddress();
            getSharedPreferences("phonehost", MODE_PRIVATE).edit().putString("last_bt_addr", lastBtAddr).apply();
        } catch (Exception ignored) {}
        int ch = pendingChannel;
        if (ch > 0) {
            lastBtChannel = ch;
            try {
                getSharedPreferences("phonehost", MODE_PRIVATE).edit().putInt("last_bt_channel", ch).apply();
            } catch (Exception ignored) {}
        }
        String localUrl = "http://127.0.0.1:" + btTunnel.getLocalPort() + "/";
        hostUrl = localUrl;
        setStatus("已通过蓝牙连接：" + safeName(device));
        dismissConnectPanel();
        // 注意：onBtConnected 可能在后台连接线程里被调用，任何 View 操作都必须 post 到主线程
        handler.post(() -> {
            if (btBanner != null) btBanner.setVisibility(View.GONE);
        });
        loadUrl(localUrl);
        // 立刻进入沉浸全屏（不等页面加载完）
        handler.post(this::hideSystemBars);
        handler.postDelayed(this::hideSystemBars, 300);
    }

    /**
     * 蓝牙隧道断开：不再把整屏不透明连接面板盖回已加载的电脑画面上（那会让手机看不到/操作不了电脑），
     * 而是保留当前画面 + 顶部一条小提示，并自动重连（优先直连上次设备/上次通道），连上后无缝刷新。
     */
    private void onBtTunnelClosed(BluetoothDevice device, String reason) {
        handler.post(() -> {
            if (mode != MODE_BT) return;
            mode = MODE_IDLE;
            setStatus(reason);
            if (btBanner != null) btBanner.setVisibility(View.VISIBLE);
            startBtReconnect(device);
        });
    }

    /** 蓝牙断线自动重连：指数退避，最多 6 次；连不上才把连接面板交给用户手动选择 */
    private void startBtReconnect(BluetoothDevice device) {
        if (device == null) { showConnectPanel(); return; }
        // 用户正在搜索附近蓝牙（例如换了电脑）：不要自动重连旧电脑，否则会打断搜索、抢蓝牙栈
        if (userDiscovery) return;
        btGen++;
        btReconnecting = true;
        btReconnectTries = 0;
        btReconnectOnce(device, 400);
    }

    private void btReconnectOnce(BluetoothDevice device, long delay) {
        handler.postDelayed(() -> {
            if (!btReconnecting || mode != MODE_IDLE) return;
            // 用户已点「搜索附近蓝牙」或手动连接别的电脑：放弃对旧电脑的重连
            if (userDiscovery) {
                btReconnecting = false;
                if (btBanner != null) btBanner.setVisibility(View.GONE);
                return;
            }
            if (btReconnectTries >= 6) {
                btReconnecting = false;
                if (btBanner != null) btBanner.setVisibility(View.GONE);
                showConnectPanel();
                return;
            }
            btReconnectTries++;
            final int attempt = btReconnectTries;
            final int gen = btGen;
            new Thread(() -> {
                if (!btReconnecting || mode != MODE_IDLE || gen != btGen || userDiscovery) return;
                // 前几次走快速路径（只试上次成功的通道），失败再退回完整探测
                BluetoothSocket s = connectChannel(device, attempt <= 3);
                if (gen != btGen) {
                    // 这轮重连已作废（用户手动操作/发起了新连接）：丢弃结果，避免两个线程互相抢连接
                    try { if (s != null) s.close(); } catch (Exception ignored) {}
                    return;
                }
                if (s != null) {
                    btReconnecting = false;
                    onBtConnected(device, s);
                } else {
                    handler.post(() -> {
                        if (btReconnecting && mode == MODE_IDLE) {
                            long next = Math.min(2500, 400L * (1L << Math.min(btReconnectTries, 2)));
                            btReconnectOnce(device, next);
                        }
                    });
                }
            }, "bt-reconnect").start();
        }, delay);
    }

    private BluetoothAdapter getAdapter() {
        BluetoothManager bm = (BluetoothManager) getSystemService(BLUETOOTH_SERVICE);
        return bm == null ? null : bm.getAdapter();
    }

    private boolean hasBtPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return checkSelfPermission(android.Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED
                    && checkSelfPermission(android.Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED;
        }
        return true;
    }

    private void requestBtPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            requestPermissions(new String[]{
                    android.Manifest.permission.BLUETOOTH_CONNECT,
                    android.Manifest.permission.BLUETOOTH_SCAN,
                    android.Manifest.permission.ACCESS_FINE_LOCATION}, REQ_PERM);
        }
    }

    private void addBtDeviceRow(BluetoothDevice d) {
        String name = "未知设备";
        try { name = d.getName() == null ? d.getAddress() : d.getName(); } catch (SecurityException ignored) {}
        Button b = new Button(this);
        b.setText("连接 " + name);
        b.setAllCaps(false);
        b.setTextColor(Color.WHITE);
        b.setBackgroundColor(Color.parseColor("#1e2632"));
        b.setOnClickListener(v -> connectBt(d));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(46));
        lp.topMargin = dp(8);
        listBox.addView(b, lp);
    }

    private void connectBt(BluetoothDevice device) {
        if (mode == MODE_BT) return;
        try {
            BluetoothAdapter a = getAdapter();
            if (a != null && a.isDiscovering()) a.cancelDiscovery();
        } catch (Exception ignored) {}
        userDiscovery = false;   // 已选定设备：结束用户搜索状态
        if (scanBtn != null) scanBtn.setEnabled(true);
        btGen++;
        btReconnecting = false;
        if (btBanner != null) btBanner.setVisibility(View.GONE);
        setStatus("蓝牙连接中…");
        new Thread(() -> {
            try {
                BluetoothSocket sock = connectChannel(device);
                if (sock == null) {
                    if (mode == MODE_IDLE) setStatus("蓝牙连接失败：请在电脑上启动「蓝牙直连」后重试");
                    return;
                }
                onBtConnected(device, sock);
            } catch (SecurityException se) {
                setStatus("缺少蓝牙权限");
            } catch (Exception e) {
                if (mode == MODE_IDLE) setStatus("蓝牙连接失败：" + e.getClass().getSimpleName());
            }
        }, "bt-connect-one").start();
    }

    private String safeName(BluetoothDevice d) {
        try { return d.getName() == null ? d.getAddress() : d.getName(); } catch (Exception e) { return "蓝牙设备"; }
    }

    private BluetoothSocket connectChannel(BluetoothDevice device) {
        return connectChannel(device, false);
    }

    /**
     * 连接设备。fast=true 用于断线重连：直接用上次成功的通道（连不上再退回完整探测），
     * 跳过长超时的 UUID 探测，重连从 10~30s 缩短到 1~2s。
     */
    private BluetoothSocket connectChannel(BluetoothDevice device, boolean fast) {
        // 蓝牙搜索会严重拖慢/打断 RFCOMM 连接：连接前务必先停掉搜索
        try {
            BluetoothAdapter a = getAdapter();
            if (a != null && a.isDiscovering()) a.cancelDiscovery();
        } catch (Exception ignored) {}
        if (fast) {
            int prev = lastBtChannel;
            if (prev <= 0) {
                try { prev = getSharedPreferences("phonehost", MODE_PRIVATE).getInt("last_bt_channel", 0); } catch (Exception ignored) {}
            }
            if (prev >= 4 && prev <= 15) {
                BluetoothSocket s = null;
                try {
                    java.lang.reflect.Method m = device.getClass().getMethod("createRfcommSocket", int.class);
                    s = (BluetoothSocket) m.invoke(device, prev);
                    final BluetoothSocket fs = s;
                    Thread t = new Thread(() -> { try { fs.connect(); } catch (Exception e1) {} }, "bt-conn-fast");
                    t.start();
                    t.join(1500);
                    if (s.isConnected()) { pendingChannel = prev; return s; }
                    try { s.close(); } catch (Exception e2) {}
                } catch (Exception e3) {
                    try { if (s != null) s.close(); } catch (Exception e4) {}
                }
            }
        }
        // 先试标准 SPP UUID（电脑端是 RFCOMM 监听，部分机型 SPP 可直接连上），再试自定义 UUID
        UUID[] uuids = new UUID[]{
                UUID.fromString(SPP_UUID),
                UUID.fromString(CUSTOM_UUID)
        };
        for (UUID u : uuids) {
            BluetoothSocket s = null;
            try {
                s = device.createRfcommSocketToServiceRecord(u);
                final BluetoothSocket fs = s;
                Thread t = new Thread(() -> { try { fs.connect(); } catch (Exception e1) {} }, "bt-conn-uuid");
                t.start();
                t.join(fast ? 1200 : 3000);
                if (s.isConnected()) { pendingChannel = 0; return s; }
                try { s.close(); } catch (Exception e2) {}
            } catch (Exception e3) {
                try { if (s != null) s.close(); } catch (Exception e4) {}
            }
        }
        // 通道 fallback：电脑端实际监听通道不固定（4~15），上次连上过的通道优先（重连/二次连接最快），
        // 其余通道再逐个探
        java.util.List<Integer> order = new ArrayList<>();
        int prevCh = lastBtChannel;
        try {
            if (prevCh <= 0) prevCh = getSharedPreferences("phonehost", MODE_PRIVATE).getInt("last_bt_channel", 0);
        } catch (Exception ignored) {}
        if (prevCh >= 4 && prevCh <= 15) order.add(prevCh);
        for (int ch = 4; ch <= 15; ch++) {
            if (ch != prevCh) order.add(ch);
        }
        for (int ch : order) {
            BluetoothSocket s = null;
            try {
                java.lang.reflect.Method m = device.getClass().getMethod("createRfcommSocket", int.class);
                s = (BluetoothSocket) m.invoke(device, ch);
                final BluetoothSocket fs = s;
                final int fch = ch;
                Thread t = new Thread(() -> { try { fs.connect(); } catch (Exception e1) {} }, "bt-conn-ch" + fch);
                t.start();
                t.join(fast ? 1200 : 3500);
                if (s.isConnected()) { pendingChannel = ch; return s; }
                try { s.close(); } catch (Exception e2) {}
            } catch (Exception e3) {
                try { if (s != null) s.close(); } catch (Exception e4) {}
            }
        }
        return null;
    }

    private void startBtReadLoop() {
        btReadThread = new Thread(() -> {
            byte[] buf = new byte[1024];
            while (btRunning && btIn != null) {
                try {
                    int n = btIn.read(buf);
                    if (n <= 0) break;
                    String line = new String(buf, 0, n, StandardCharsets.UTF_8).trim();
                    if (line.startsWith("URL ")) {
                        final String url = line.substring(4).trim();
                        handler.post(() -> {
                            if (mode != MODE_WIFI) { hostUrl = url; loadUrl(url); }
                        });
                    } else if (line.equals("BYE")) {
                        break;
                    }
                } catch (Exception e) {
                    break;
                }
            }
            btRunning = false;
        }, "bt-read");
        btReadThread.start();
    }

    // ------------------------------------------------------------------ JS 桥
    private class Bridge {
        @JavascriptInterface
        public void onConnected() {
            dismissConnectPanel();
            handler.post(() -> {
                // 沉浸式全屏由页面 onFullscreen(true) 与这里共同保证；用 SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                // 自动隐藏状态栏与导航栏，避免 App 界面抢占/遮挡电脑画面
                hideSystemBars();
            });
        }

        @JavascriptInterface
        public void onExit() {
            handler.post(() -> {
                Toast.makeText(MainActivity.this, "已退出", Toast.LENGTH_SHORT).show();
                finishAndRemoveTask();
            });
        }

        @JavascriptInterface
        public void onRotate(int degrees) {
            handler.post(() -> setOrientation(degrees));
        }

        @JavascriptInterface
        public void onFullscreen(boolean on) {
            handler.post(() -> {
                if (on) hideSystemBars(); else showSystemBars();
            });
        }

        @JavascriptInterface
        public String getDeviceInfo() {
            try {
                JSONObject o = new JSONObject();
                o.put("w", getResources().getDisplayMetrics().widthPixels);
                o.put("h", getResources().getDisplayMetrics().heightPixels);
                o.put("dpr", getResources().getDisplayMetrics().density);
                return o.toString();
            } catch (Exception e) {
                return "{}";
            }
        }
    }

    private void setOrientation(int degrees) {
        if (degrees == 0) {
            setRequestedOrientation(android.content.pm.ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);
        } else if (degrees == 90) {
            setRequestedOrientation(android.content.pm.ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE);
        } else if (degrees == 270) {
            setRequestedOrientation(android.content.pm.ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE);
        }
    }

    private void hideSystemBars() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            WindowInsetsController c = getWindow().getInsetsController();
            if (c != null) {
                c.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                c.hide(WindowInsets.Type.statusBars() | WindowInsets.Type.navigationBars());
            }
        }
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION);
    }

    private void showSystemBars() {
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_LAYOUT_STABLE);
    }

    // ------------------------------------------------------------------ 生命周期 / 返回键自动退出
    @Override
    public void onBackPressed() {
        // 返回键：直接退出控制（不回到引导页），长按才彻底结束
        exitApp();
    }

    private void exitApp() {
        try {
            btReconnecting = false;
            try {
                BluetoothAdapter ad = getAdapter();
                if (ad != null && ad.isDiscovering()) ad.cancelDiscovery();
            } catch (Exception ignored) {}
            btRunning = false;
            if (btTunnel != null) { try { btTunnel.close(); } catch (Exception ignored) {} btTunnel = null; }
            if (btSocket != null) btSocket.close();
        } catch (Exception ignored) {
        }
        try {
            if (webView != null) {
                webView.loadUrl("about:blank");
                webView.destroy();
                webView = null;
            }
        } catch (Exception ignored) {
        }
        finishAndRemoveTask();
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        btReconnecting = false;
        try {
            BluetoothAdapter ad = getAdapter();
            if (ad != null && ad.isDiscovering()) ad.cancelDiscovery();
        } catch (Exception ignored) {}
        try {
            btRunning = false;
            if (btTunnel != null) { try { btTunnel.close(); } catch (Exception ignored) {} btTunnel = null; }
            if (btSocket != null) btSocket.close();
        } catch (Exception ignored) {}
        try { unregisterReceiver(btReceiver); } catch (Exception ignored) {}
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_PERM) {
            boolean all = true;
            for (int g : grantResults) if (g != PackageManager.PERMISSION_GRANTED) all = false;
            if (all) {
                setStatus("权限已授予，继续连接…");
                handler.postDelayed(this::autoStart, 300);
            } else {
                setStatus("未授予蓝牙权限：可用 Wi-Fi 地址方式连接");
            }
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == 101) {
            handler.postDelayed(this::scanBluetooth, 500);
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        hideSystemBars();
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideSystemBars();
    }

    @Override
    public boolean dispatchTouchEvent(android.view.MotionEvent ev) {
        // 手指在屏幕顶部区域滑动时立刻重新隐藏系统栏：避免下拉工具栏时系统通知栏/状态栏被带出来
        if (mode != MODE_IDLE && ev.getY() < dp(72)) {
            int act = ev.getActionMasked();
            if (act == android.view.MotionEvent.ACTION_MOVE) {
                hideSystemBars();
            } else if (act == android.view.MotionEvent.ACTION_UP || act == android.view.MotionEvent.ACTION_CANCEL) {
                // 抬手后再补几次，把系统栏下拉手势带出来的状态栏/导航栏立即收回去
                handler.post(this::hideSystemBars);
                handler.postDelayed(this::hideSystemBars, 120);
                handler.postDelayed(this::hideSystemBars, 380);
                handler.postDelayed(this::hideSystemBars, 700);
                handler.postDelayed(this::hideSystemBars, 1100);
            }
        }
        return super.dispatchTouchEvent(ev);
    }
}
