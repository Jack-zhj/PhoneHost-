package com.phonehost.remote;

import android.bluetooth.BluetoothSocket;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * 蓝牙 RFCOMM 数据隧道 —— 手机端。
 *
 * 手机在本地 127.0.0.1:8765 起一个代理端口，WebView 访问本地地址，
 * 所有 HTTP / WebSocket 字节都被封装成帧、经蓝牙发到电脑端，
 * 电脑端再转发给本机的页面服务（8765）。这样没有同一 Wi-Fi 也能完整使用。
 *
 * 帧格式：1 字节类型 + 4 字节大端长度 + 载荷
 *   'O' OPEN  : cid(4) + 端口字符串
 *   'D' DATA  : cid(4) + 原始字节
 *   'C' CLOSE : cid(4)
 */
public class BtTunnel {

    public interface Listener {
        void onTunnelClosed(String reason);
    }

    private static final int T_OPEN = 'O';
    private static final int T_DATA = 'D';
    private static final int T_CLOSE = 'C';
    private static final int T_HELLO = 'H';

    private final BluetoothSocket btSocket;
    private final InputStream btIn;
    private final OutputStream btOut;
    private final Object writeLock = new Object();
    private final Map<Integer, Socket> locals = new ConcurrentHashMap<>();
    private final Object idLock = new Object();
    private int nextId = 1;

    private volatile boolean running = false;
    private volatile boolean timedOut = false;
    private volatile boolean writeTimeoutSet = false;
    private ServerSocket server;
    private int localPort = 0;
    private final Listener listener;

    public BtTunnel(BluetoothSocket sock, Listener listener) throws IOException {
        this.btSocket = sock;
        this.btIn = sock.getInputStream();
        this.btOut = sock.getOutputStream();
        this.listener = listener;
    }

    public int getLocalPort() {
        return localPort;
    }

    public void start() throws IOException {
        // 本地代理端口：优先 8765，被占用则顺延
        ServerSocket ss = null;
        for (int p = 8765; p <= 8775; p++) {
            try {
                ServerSocket c = new ServerSocket(p, 8, InetAddress.getByName("127.0.0.1"));
                ss = c;
                localPort = p;
                break;
            } catch (IOException ignored) {
            }
        }
        if (ss == null) throw new IOException("no local port");
        this.server = ss;
        running = true;
        new Thread(this::acceptLoop, "bt-tunnel-accept").start();
        new Thread(this::readLoop, "bt-tunnel-read").start();
    }

    private void acceptLoop() {
        while (running) {
            try {
                Socket local = server.accept();
                int cid;
                synchronized (idLock) { cid = nextId++; }
                locals.put(cid, local);
                // OPEN 帧：cid + 目标端口
                byte[] portBytes = String.valueOf(8765).getBytes();
                byte[] payload = new byte[4 + portBytes.length];
                putInt(payload, 0, cid);
                System.arraycopy(portBytes, 0, payload, 4, portBytes.length);
                writeFrame(T_OPEN, payload);
                final int fcid = cid;
                final Socket flocal = local;
                new Thread(() -> pipeLocalToBt(fcid, flocal), "bt-tunnel-up-" + cid).start();
            } catch (IOException e) {
                if (!running) break;
            }
        }
    }

    /** 本地（WebView 发起的连接）→ 蓝牙 */
    private void pipeLocalToBt(int cid, Socket local) {
        try {
            local.setTcpNoDelay(true);
            InputStream in = local.getInputStream();
            // 块小一点：输入指令（几字节）不会被大块数据拖在后面排队
            byte[] buf = new byte[4096];
            while (running) {
                int n = in.read(buf);
                if (n <= 0) break;
                byte[] payload = new byte[4 + n];
                putInt(payload, 0, cid);
                System.arraycopy(buf, 0, payload, 4, n);
                writeFrame(T_DATA, payload);
            }
        } catch (Exception ignored) {
        } finally {
            try { local.close(); } catch (Exception ignored) {}
            locals.remove(cid);
            try {
                byte[] p = new byte[4];
                putInt(p, 0, cid);
                writeFrame(T_CLOSE, p);
            } catch (Exception ignored) {}
        }
    }

    /** 蓝牙 → 本地（电脑返回的数据） */
    private void readLoop() {
        String reason = "蓝牙连接已断开";
        try {
            byte[] head = new byte[5];
            while (running) {
                readFully(head, 5);
                int type = head[0] & 0xFF;
                int len = ((head[1] & 0xFF) << 24) | ((head[2] & 0xFF) << 16)
                        | ((head[3] & 0xFF) << 8) | (head[4] & 0xFF);
                if (len < 0 || len > 16 * 1024 * 1024) break;
                byte[] payload = new byte[len];
                if (len > 0) readFully(payload, len);
                if (type == T_HELLO) {
                    continue;
                }
                if (len < 4) continue;
                int cid = ((payload[0] & 0xFF) << 24) | ((payload[1] & 0xFF) << 16)
                        | ((payload[2] & 0xFF) << 8) | (payload[3] & 0xFF);
                if (type == T_DATA) {
                    Socket local = locals.get(cid);
                    if (local != null) {
                        try {
                            OutputStream out = local.getOutputStream();
                            out.write(payload, 4, len - 4);
                            out.flush();
                        } catch (Exception ignored) {
                        }
                    }
                } else if (type == T_CLOSE) {
                    Socket local = locals.remove(cid);
                    if (local != null) {
                        try { local.close(); } catch (Exception ignored) {}
                    }
                }
            }
        } catch (Exception e) {
            reason = "蓝牙连接中断：" + e.getClass().getSimpleName();
        } finally {
            close();
            if (listener != null) listener.onTunnelClosed(reason);
        }
    }

    /**
     * 写一帧到蓝牙。带写超时：蓝牙带宽只有几十 KB/s，一旦对端卡住/断流，
     * 不能让写线程无限阻塞（否则后续点击等输入都会排在后面，表现为十几秒延迟）。
     * 多数机型 android.bluetooth.BluetoothSocket 提供 setWriteTimeout（隐藏 API，反射调用，失败则忽略）。
     */
    private void writeFrame(int type, byte[] payload) {
        synchronized (writeLock) {
            try {
                byte[] head = new byte[5];
                head[0] = (byte) type;
                head[1] = (byte) ((payload.length >>> 24) & 0xFF);
                head[2] = (byte) ((payload.length >>> 16) & 0xFF);
                head[3] = (byte) ((payload.length >>> 8) & 0xFF);
                head[4] = (byte) (payload.length & 0xFF);
                if (btOut != null && !timedOut) {
                    // 仅在首次写之前设置一次写超时（反射，失败不影响功能）
                    if (!writeTimeoutSet) {
                        writeTimeoutSet = true;
                        try {
                            java.lang.reflect.Method m = btSocket.getClass().getMethod("setWriteTimeout", int.class);
                            m.invoke(btSocket, 5000);
                        } catch (Throwable ignored) {}
                    }
                }
                btOut.write(head);
                if (payload.length > 0) btOut.write(payload);
                btOut.flush();
            } catch (Exception e) {
                // 写超时/写失败 → 判定隧道已死，主动关闭让上层重连（不再让输入无限排队）
                timedOut = true;
                running = false;
                try { btSocket.close(); } catch (Exception ignored) {}
            }
        }
    }

    /** 隧道是否已不可用（写超时/断开） */
    public boolean isBroken() {
        return timedOut || !running;
    }

    private void readFully(byte[] buf, int n) throws IOException {
        int off = 0;
        while (off < n) {
            int r = btIn.read(buf, off, n - off);
            if (r <= 0) throw new IOException("eof");
            off += r;
        }
    }

    private static void putInt(byte[] b, int off, int v) {
        b[off] = (byte) ((v >>> 24) & 0xFF);
        b[off + 1] = (byte) ((v >>> 16) & 0xFF);
        b[off + 2] = (byte) ((v >>> 8) & 0xFF);
        b[off + 3] = (byte) (v & 0xFF);
    }

    public void close() {
        running = false;
        try { if (server != null) server.close(); } catch (Exception ignored) {}
        for (Socket s : locals.values()) {
            try { s.close(); } catch (Exception ignored) {}
        }
        locals.clear();
        try { btSocket.close(); } catch (Exception ignored) {}
    }
}
