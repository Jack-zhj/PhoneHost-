"""「手机控制电脑」Web 服务：同端口提供 HTML 页面 + WebSocket 画面/输入。

- 手机浏览器扫码打开 http://<电脑IP>:<端口> 即可看到电脑画面并触控操作
- 画面按手机屏幕物理分辨率自适应抓取宽度；横竖屏自动重排，竖屏可旋转铺满
- 手势：单击=左键、双击=双击、长按/双指轻点/右键模式=右键、拖动=按住拖动、双指滑动=滚轮
- 也支持「USB 直连」：adb reverse 把电脑端口转发到手机 localhost（无需同 Wi-Fi）
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import struct
import threading
import time
from collections import deque
from typing import Deque, Dict, List, Optional, Set

from PIL import Image, ImageChops

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

from .input_inject import InputInjector

CAST_PROXY_PORT = 8654   # 与本机 CastServer 默认端口一致（电视投屏页 /cast）
from .screen_capture import ScreenCapturer

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="theme-color" content="#0b0e13">
<title>手机控制电脑</title>
<style>
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  html,body{margin:0;width:100%;height:100%;background:#000;color:#e6edf3;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;overflow:hidden;overscroll-behavior:none}
  #stage{position:fixed;inset:0;background:#000;overflow:hidden;touch-action:none;user-select:none;-webkit-user-select:none}
  #screen{position:absolute;left:50%;top:50%;transform-origin:50% 50%;display:block;pointer-events:none;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none;background:#000;will-change:transform}
  /* 顶部悬浮工具栏：毛玻璃胶囊 */
  /* 顶部下拉工具栏：连接后整条收起滑出屏幕顶部，从屏幕顶部边缘向下滑动即可拉出 */
  #hud{position:fixed;left:50%;top:calc(8px + env(safe-area-inset-top));transform:translateX(-50%);z-index:10;display:flex;gap:5px;align-items:center;flex-wrap:wrap;justify-content:center;width:max-content;max-width:calc(100vw - 14px);background:rgba(12,16,23,.72);padding:6px 8px;border-radius:18px;border:1px solid rgba(255,255,255,.09);box-shadow:0 10px 30px rgba(0,0,0,.5),inset 0 1px 0 rgba(255,255,255,.06);backdrop-filter:blur(18px) saturate(160%);-webkit-backdrop-filter:blur(18px) saturate(160%);font-size:12px;transition:transform .26s cubic-bezier(.22,.9,.3,1),opacity .22s ease;will-change:transform}
  #hud b{color:#6ee7b7;font-weight:600;padding:0 6px 0 4px;white-space:nowrap;letter-spacing:.2px}
  #hud.hide{opacity:0;transform:translateX(-50%) translateY(calc(-100% - 26px));pointer-events:none}
  #hud.drag{transition:none}
  /* 收起后只保留细拉手；展开/收起状态切换由 .hide 控制 */
  html.appmode #hud:not(.hide){box-shadow:0 12px 34px rgba(0,0,0,.55),inset 0 1px 0 rgba(255,255,255,.08)}
  /* 顶部细拉手：只在 App 模式且工具栏收起时显示（下拉或点击都能展开；位置略低于顶边，避开系统下拉手势区） */
  #pullTab{position:fixed;left:50%;top:calc(48px + env(safe-area-inset-top));transform:translateX(-50%);width:150px;height:40px;z-index:9;display:none;align-items:center;justify-content:center;background:transparent;border:none;cursor:pointer}
  #pullTab i{display:block;width:56px;height:4px;border-radius:4px;background:rgba(255,255,255,.32);box-shadow:0 1px 8px rgba(0,0,0,.5);transition:background .15s,width .15s}
  #pullTab:active i{background:rgba(255,255,255,.65);width:72px}
  html.appmode #pullTab{display:flex}
  html.appmode.hudopen #pullTab{display:none}
  /* App 模式下工具栏更紧凑：状态缩成小圆点，按钮更小，保持单行（放不下时可横向滑动） */
  html.appmode #hud{gap:3px;padding:5px 7px;border-radius:20px;max-width:calc(100vw - 18px);flex-wrap:nowrap;overflow-x:auto;overflow-y:hidden;scrollbar-width:none;-ms-overflow-style:none;justify-content:flex-start}
  html.appmode #hud::-webkit-scrollbar{display:none}
  html.appmode #hud b{width:7px;height:7px;padding:0;margin:0 3px 0 2px;border-radius:50%;background:#34d399;color:transparent;font-size:0;overflow:hidden;flex:none;box-shadow:0 0 6px rgba(52,211,153,.7)}
  html.appmode #hud .btn{padding:5px 7px;font-size:10.5px;flex:none}
  .btn{background:rgba(255,255,255,.07);border:1px solid rgba(255,255,255,.08);color:#dbe3ec;border-radius:999px;padding:5px 11px;font-size:11.5px;line-height:1.25;font-weight:500;letter-spacing:.2px;transition:background .15s,box-shadow .15s,transform .08s;white-space:nowrap}
  .btn:active{transform:scale(.94);background:rgba(255,255,255,.14)}
  .btn.on{background:linear-gradient(135deg,#3b82f6,#6366f1);border-color:rgba(147,197,253,.55);color:#fff;box-shadow:0 4px 14px rgba(59,130,246,.45)}
  #keys{position:fixed;left:50%;bottom:calc(10px + env(safe-area-inset-bottom));transform:translateX(-50%);z-index:10;display:none;flex-wrap:wrap;gap:6px;padding:8px;width:max-content;max-width:calc(100vw - 12px);background:rgba(12,16,23,.72);border:1px solid rgba(255,255,255,.09);border-radius:18px;box-shadow:0 10px 30px rgba(0,0,0,.5);backdrop-filter:blur(18px) saturate(160%);-webkit-backdrop-filter:blur(18px) saturate(160%);justify-content:center}
  #keys.show{display:flex}
  #keys button{min-width:46px;height:40px;border-radius:12px;background:rgba(255,255,255,.07);border:1px solid rgba(255,255,255,.08);color:#dbe3ec;font-size:13px;transition:background .12s,transform .08s}
  #keys button:active{background:rgba(99,102,241,.45);transform:scale(.94)}
  #toast{position:fixed;left:50%;top:50%;transform:translate(-50%,-50%);background:rgba(12,16,23,.86);padding:10px 18px;border-radius:14px;border:1px solid rgba(255,255,255,.1);box-shadow:0 12px 34px rgba(0,0,0,.5);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);font-size:13px;display:none;z-index:20;text-align:center;line-height:1.7;max-width:84vw;pointer-events:none;white-space:pre-line;color:#e8eef6}
  #kb{position:fixed;left:50%;bottom:calc(10px + env(safe-area-inset-bottom));transform:translateX(-50%);z-index:15;display:none;width:calc(100vw - 16px);max-width:520px;padding:8px;background:rgba(12,16,23,.82);border:1px solid rgba(255,255,255,.1);border-radius:18px;box-shadow:0 12px 34px rgba(0,0,0,.55);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px)}
  #kb input{width:100%;padding:11px 13px;border-radius:12px;border:1px solid rgba(255,255,255,.1);background:rgba(255,255,255,.06);color:#e8eef6;font-size:16px;outline:none}
  #kb input:focus{border-color:rgba(99,102,241,.65);box-shadow:0 0 0 3px rgba(99,102,241,.18)}
</style>
</head>
<body>
<div id="stage"><canvas id="screen"></canvas></div>
<div id="pullTab"><i></i></div>
<div id="hud">
  <b id="status">连接中…</b>
  <button class="btn" id="btnKb">键盘</button>
  <button class="btn" id="btnKeys">按键</button>
  <button class="btn" id="btnCast">投屏</button>
  <button class="btn" id="btnRight">右键</button>
  <button class="btn" id="btnRot">旋转</button>
  <button class="btn" id="btnFit">铺满</button>
  <button class="btn" id="btnFs">全屏</button>
  <button class="btn" id="btnExit" style="display:none">退出</button>
</div>
<div id="kb"><input id="kbInput" type="text" enterkeyhint="send" placeholder="输入文字后按回车发送到电脑" autocomplete="off"></div>
<div id="keys">
  <button data-k="Enter">回车</button>
  <button data-k="Backspace">退格</button>
  <button data-k="Escape">Esc</button>
  <button data-k="Tab">Tab</button>
  <button data-k="Delete">Del</button>
  <button data-k="ArrowUp">↑</button>
  <button data-k="ArrowDown">↓</button>
  <button data-k="ArrowLeft">←</button>
  <button data-k="ArrowRight">→</button>
</div>
<div id="castWrap" style="position:fixed;inset:0;z-index:40;background:#080b10;display:none;flex-direction:column">
  <div style="display:flex;align-items:center;gap:8px;padding:calc(8px + env(safe-area-inset-top)) 12px 8px;background:rgba(12,16,23,.96);border-bottom:1px solid #1c2532">
    <b style="flex:1;font-size:14px;color:#e6edf3">📺 电视投屏</b>
    <button class="btn" id="btnCastClose">返回电脑画面</button>
  </div>
  <iframe id="castFrame" style="flex:1;border:0;width:100%;background:#080b10" allow="fullscreen; autoplay"></iframe>
</div>
<div id="toast"></div>
<script>
(function(){
  var img=document.getElementById('screen');
  var ctx=img.getContext('2d',{alpha:false,desynchronized:true});
  var stage=document.getElementById('stage');
  var statusEl=document.getElementById('status');
  var toast=document.getElementById('toast');
  var btnRight=document.getElementById('btnRight');
  var btnRot=document.getElementById('btnRot');
  var btnFit=document.getElementById('btnFit');
  var btnFs=document.getElementById('btnFs');
  var btnExit=document.getElementById('btnExit');
  var APP = (typeof window.phonehost !== 'undefined' && window.phonehost);
  var kbInput=document.getElementById('kbInput');
  var ws=null, wsUrl=null;
  // 访问令牌（公网隧道模式下由电脑端生成，页面地址带 ?k=<token>）：
  // 页面打开时记入 sessionStorage，之后 WebSocket 连接自动带上，刷新/重连都不会丢
  var ACCESS_K='';
  try{
    var qs=new URLSearchParams(location.search);
    ACCESS_K=qs.get('k')||'';
    if(ACCESS_K){ try{ sessionStorage.setItem('ph_k',ACCESS_K); }catch(e){} }
    else{ try{ ACCESS_K=sessionStorage.getItem('ph_k')||''; }catch(e){} }
    if(!ACCESS_K){
      // 地址里 hash 也兼容（如 #k=xxx）
      var mh=location.hash.match(/[#&]k=([^&]+)/);
      if(mh){ ACCESS_K=mh[1]; try{ sessionStorage.setItem('ph_k',ACCESS_K); }catch(e){} }
    }
  }catch(e){}
  var sw=1920, sh=1080;                    // 电脑桌面像素尺寸
  var L={dw:0,dh:0,rot:0,vw:0,vh:0};       // 当前布局：未旋转显示尺寸(dw,dh)、旋转角、视口
  var rotPref='auto';
  var fitMode='cover';                   // 'cover' 按屏幕铺满 / 'contain' 完整显示（留黑边）
  try{ rotPref=localStorage.getItem('ph_rot')||'auto'; }catch(e){}
  try{ fitMode=localStorage.getItem('ph_fit')||'cover'; }catch(e){}
  var rightMode=false;
  var lastTap={t:0,cx:0,cy:0};
  var pendingClick=null;
  var singleTimer=null, longTimer=null, moveTimer=null, reportTimer=null;
  var mode='idle', down=null, two=null;
  var pull=null, PULL_START=98, PULL_SHOW=36;
  var lastMoveSent=0, pendingMove=null, mouseMoveAt=0;
  var tipped=false;
  var APP_HUD={el:null,open:false,timer:null};
  function appHudSet(open){
    if(!APP_HUD.el) return;
    APP_HUD.open=!!open;
    APP_HUD.el.classList.toggle('hide', !open);
    APP_HUD.el.classList.remove('drag');
    document.documentElement.classList.toggle('hudopen', !!open);
    if(APP_HUD.timer){ clearTimeout(APP_HUD.timer); APP_HUD.timer=null; }
    if(open) appHudSchedule();
  }
  function appHudSchedule(){
    if(APP_HUD.timer) clearTimeout(APP_HUD.timer);
    APP_HUD.timer=setTimeout(function(){
      APP_HUD.timer=null;
      if(!APP_HUD.open) return;
      // 正在输入文字或按键面板打开时不自动收起
      var kb=document.getElementById('kb'), keys=document.getElementById('keys');
      if((kb && kb.style.display==='block') || (keys && keys.classList.contains('show'))){
        appHudSchedule(); return;
      }
      appHudSet(false);
    }, 5200);
  }

  function nowMs(){ return Date.now(); }
  function buzz(ms){ try{ if(navigator.vibrate) navigator.vibrate(ms); }catch(e){} }
  function showToast(t,ms){ toast.textContent=t; toast.style.display='block'; clearTimeout(toast._t); toast._t=setTimeout(function(){ toast.style.display='none'; }, ms||1400); }
  function setStatus(t,ok){ statusEl.textContent=t; statusEl.style.color=ok?'#4ade80':'#f5c76b'; }
  function send(o){ if(ws && ws.readyState===1){ ws.send(JSON.stringify(o)); } }

  // ---------- 投屏页 RPC 桥：iframe 里的 /cast 页把 POST 等请求交给外层页面，
  // 走同一条 WebSocket 转发到电脑端（公网隧道 / 手机 App 下 iframe 的 fetch 带不上令牌、
  // 且隧道对带请求体的 POST 支持不好，走 WS 就都通了） ----------
  var castPending={}, castSeq=0;
  function b64utf8(s){
    try{
      var u8=new TextEncoder().encode(s||''), bin='', CH=0x8000;
      for(var i=0;i<u8.length;i+=CH){ bin+=String.fromCharCode.apply(null,u8.subarray(i,i+CH)); }
      return btoa(bin);
    }catch(e){ try{ return btoa(unescape(encodeURIComponent(s||''))); }catch(e2){ return ''; } }
  }
  window.__phCastRpc=function(method,path,headers,bodyText){
    return new Promise(function(resolve){
      if(!ws || ws.readyState!==1){ resolve({status:503,text:JSON.stringify({ok:false,error:'电脑画面未连接'})}); return; }
      var id=++castSeq;
      castPending[id]=resolve;
      send({type:'cast_req',id:id,method:method||'GET',path:path||'/cast',headers:headers||{},body:bodyText?b64utf8(bodyText):''});
      setTimeout(function(){
        if(castPending[id]){ delete castPending[id]; resolve({status:504,text:JSON.stringify({ok:false,error:'投屏请求超时'})}); }
      }, 60000);
    });
  };

  // ---------- 旋转与铺满布局 ----------
  function isPortrait(){ return window.innerHeight >= window.innerWidth; }
  function wantedRot(){
    if(rotPref==='auto') return isPortrait()?90:0;
    return parseInt(rotPref,10)||0;
  }
  function layout(){
    var vw=window.innerWidth, vh=window.innerHeight;
    var rot=wantedRot();
    var iw=sw||1920, ih=sh||1080;
    var f=(fitMode==='cover')?Math.max:Math.min;
    var s=(rot%180===0)?f(vw/iw, vh/ih):f(vh/iw, vw/ih);
    if(!isFinite(s)||s<=0) s=0.1;
    var dw=iw*s, dh=ih*s;
    img.style.width=dw.toFixed(2)+'px';
    img.style.height=dh.toFixed(2)+'px';
    img.style.transform='translate(-50%,-50%) rotate('+rot+'deg)';
    L={dw:dw,dh:dh,rot:rot,vw:vw,vh:vh,fit:fitMode};
    btnRot.textContent=(rotPref==='auto')?'旋转:自动':('旋转:'+rotPref+'°');
    btnFit.textContent=(fitMode==='cover')?'铺满:开':'铺满:关';
    btnFit.classList.toggle('on',fitMode==='cover');
    if(APP){
      if(typeof phonehost.onConnected === 'function'){ try{ phonehost.onConnected(); }catch(e){} }
      if(typeof phonehost.onFullscreen === 'function'){ try{ phonehost.onFullscreen(true); }catch(e){} }
    }
    reportViewport();
  }
  function reportViewport(){
    if(reportTimer) return;
    reportTimer=setTimeout(function(){
      reportTimer=null;
      send({type:'viewport',w:window.innerWidth,h:window.innerHeight,dpr:window.devicePixelRatio||1,rot:L.rot,fit:L.fit});
    },150);
  }
  // 屏幕坐标 → 电脑桌面像素坐标（含旋转逆变换）
  function toScreen(cx,cy){
    if(!L.dw||!L.dh) return {x:0,y:0,inside:false};
    var dx=cx-L.vw/2, dy=cy-L.vh/2;
    var r=L.rot*Math.PI/180, c=Math.cos(r), s=Math.sin(r);
    var ux=dx*c+dy*s, uy=-dx*s+dy*c;
    var nx=ux/L.dw+0.5, ny=uy/L.dh+0.5;
    var inside=(nx>=0&&nx<=1&&ny>=0&&ny<=1);
    return {x:Math.max(0,Math.min(sw-1,Math.round(nx*sw))), y:Math.max(0,Math.min(sh-1,Math.round(ny*sh))), inside:inside};
  }

  // ---------- WebSocket ----------
  function connect(){
    var proto=(location.protocol==='https:')?'wss://':'ws://';
    wsUrl=proto+location.host+'/ws'+(ACCESS_K?('?k='+encodeURIComponent(ACCESS_K)):'');
    setStatus('连接中…',false);
    try{ ws=new WebSocket(wsUrl); }catch(e){ setStatus('连接失败',false); setTimeout(connect,1500); return; }
    ws.binaryType='arraybuffer';
    ws.onopen=function(){
      setStatus('已连接',true);
      reportViewport();
      if(!tipped){ tipped=true; showToast('单击=左键  双击=双击\n长按=右键  双指轻点=右键\n单指拖动=拖拽  双指滑动=滚动',3000); }
    };
    ws.onclose=function(){ setStatus('已断开，重连中…',false); setTimeout(connect,1500); };
    ws.onerror=function(){ setStatus('连接异常',false); };
    ws.onmessage=function(ev){
      if(typeof ev.data==='string'){
        try{
          var m=JSON.parse(ev.data);
          if(m.type==='size'&&m.w&&m.h){ sw=m.w; sh=m.h; layout(); }
          else if(m.type==='cast_res'){
            var cb=castPending[m.id];
            if(cb){ delete castPending[m.id]; cb({status:m.status,text:m.text||''}); }
          }
        }catch(e){}
        return;
      }
      // 二进制协议：
      //   整帧（WebP/JPEG 原始字节）        → 覆盖整个 canvas
      //   "PHU1" + 补丁列表（变化区域小图块）→ 只重绘变化区域（蓝牙高清档用，省带宽）
      // 必须按顺序逐包应用（补丁丢失会让画面局部过期）；但整帧会覆盖全屏，
      // 所以收到整帧时可以直接清掉还没处理的旧补丁，天然合并积压、保证跟手。
      if(ev.data.byteLength>=4){
        var u8=new Uint8Array(ev.data,0,4);
        var isPatch=(u8[0]===80&&u8[1]===72&&u8[2]===85&&u8[3]===49);
        if(!isPatch){
          // 整帧会覆盖全屏：丢掉还没处理的旧补丁；但这些包已算「在途」，必须补发 ack，
          // 否则服务端的 ack 计数永远对不上（门控要等 3s 超时才放行，操作会一顿一顿的）
          var dropped=rxQueue.length;
          rxQueue.length=0;
          if(dropped>0){ send({type:'ack',n:dropped}); }
        }
      }
      rxQueue.push(ev.data);
      if(!rxBusy) pumpRx();
    };
  }
  var rxQueue=[], rxBusy=false, canvasW=0, canvasH=0;
  function pumpRx(){
    if(!rxQueue.length){ rxBusy=false; return; }
    rxBusy=true;
    var buf=rxQueue.shift();
    // 应用（画完）这一包后立刻回 ack：公网隧道下服务端按 ack 控制「已发未确认」帧数（最多 1 帧），
    // 只推最新画面，旧帧不会在隧道缓冲里积压（实测 serveo 下行只有 ~17KB/s）
    applyPacket(buf).then(function(){ send({type:'ack'}); pumpRx(); }, function(){ send({type:'ack'}); pumpRx(); });
  }
  function mimeOf(u8){
    if(u8.length>=4&&u8[0]===82&&u8[1]===73&&u8[2]===70&&u8[3]===70) return 'image/webp';
    return 'image/jpeg';
  }
  function applyPacket(buf){
    var u8=new Uint8Array(buf,0,Math.min(4,buf.byteLength));
    if(u8.length>=4&&u8[0]===80&&u8[1]===72&&u8[2]===85&&u8[3]===49) return applyPatches(buf);
    return drawWhole(buf);
  }
  function decodeBlob(blob, cb){
    if(window.createImageBitmap){
      createImageBitmap(blob).then(function(bmp){ cb(bmp,bmp.width,bmp.height); try{ if(bmp.close) bmp.close(); }catch(e){} },
                              function(){ cb(null,0,0); });
    } else {
      var url=URL.createObjectURL(blob); var im=new Image();
      im.onload=function(){ cb(im,im.naturalWidth,im.naturalHeight); URL.revokeObjectURL(url); };
      im.onerror=function(){ cb(null,0,0); URL.revokeObjectURL(url); };
      im.src=url;
    }
  }
  function drawWhole(buf){
    return new Promise(function(resolve){
      var blob=new Blob([buf],{type:mimeOf(new Uint8Array(buf,0,Math.min(4,buf.byteLength)))});
      decodeBlob(blob, function(src,w,h){
        if(src){
          if(canvasW!==w||canvasH!==h){ canvasW=w; canvasH=h; img.width=w; img.height=h; }
          try{ ctx.drawImage(src,0,0); }catch(e){}
        }
        resolve();
      });
    });
  }
  function applyPatches(buf){
    return new Promise(function(resolve){
      try{
        var dv=new DataView(buf);
        var n=dv.getUint16(4,false), off=6, jobs=[];
        for(var i=0;i<n;i++){
          var x=dv.getUint16(off,false), y=dv.getUint16(off+2,false),
              w=dv.getUint16(off+4,false), h=dv.getUint16(off+6,false),
              len=dv.getUint32(off+8,false);
          off+=12;
          jobs.push({x:x,y:y,w:w,h:h,buf:buf.slice(off,off+len)});
          off+=len;
        }
        var k=0;
        function step(){
          if(k>=jobs.length){ resolve(); return; }
          var j=jobs[k++];
          var b=new Uint8Array(j.buf,0,Math.min(4,j.buf.byteLength));
          decodeBlob(new Blob([j.buf],{type:mimeOf(b)}), function(src,w,h){
            if(src && canvasW>0){ try{ ctx.drawImage(src,j.x,j.y); }catch(e){} }
            step();
          });
        }
        step();
      }catch(e){ resolve(); }
    });
  }

  function sendMove(x,y){
    var t=nowMs();
    if(t-lastMoveSent>=34){ lastMoveSent=t; send({type:'move',x:x,y:y}); }
    else{
      pendingMove={x:x,y:y};
      if(!moveTimer) moveTimer=setTimeout(function(){
        moveTimer=null;
        if(pendingMove){ send({type:'move',x:pendingMove.x,y:pendingMove.y}); lastMoveSent=nowMs(); pendingMove=null; }
      },34);
    }
  }

  // ---------- 点击/双击/右键 ----------
  function clearPendingClick(){
    if(singleTimer){ clearTimeout(singleTimer); singleTimer=null; }
    pendingClick=null;
  }
  function scheduleClick(p){
    if(singleTimer){
      clearTimeout(singleTimer); singleTimer=null;
      if(pendingClick){ send({type:'click',x:pendingClick.x,y:pendingClick.y,button:'left'}); }
    }
    pendingClick={x:p.x,y:p.y};
    // 单双击判定窗口缩到 170ms：双击仍可识别，单击延迟明显更低、更跟手
    singleTimer=setTimeout(function(){
      singleTimer=null;
      if(pendingClick){ send({type:'click',x:pendingClick.x,y:pendingClick.y,button:'left'}); pendingClick=null; }
    },170);
  }
  function setRightMode(on){
    rightMode=!!on;
    btnRight.classList.toggle('on',rightMode);
    if(rightMode) showToast('右键模式：点屏幕任意位置 = 右键',1600);
  }
  function handleTap(p,cx,cy){
    if(!p.inside){ lastTap={t:0,cx:0,cy:0}; return; }
    if(rightMode){
      clearPendingClick();
      send({type:'click',x:p.x,y:p.y,button:'right'});
      setRightMode(false); buzz(18); showToast('右键',700);
      lastTap={t:0,cx:0,cy:0};
      return;
    }
    var t=nowMs();
    if(lastTap.t && t-lastTap.t<300 && Math.hypot(cx-lastTap.cx,cy-lastTap.cy)<34){
      clearPendingClick();
      lastTap={t:0,cx:0,cy:0};
      send({type:'dblclick',x:p.x,y:p.y,button:'left'});
      buzz(14); showToast('双击',700);
      return;
    }
    lastTap={t:t,cx:cx,cy:cy};
    scheduleClick(p);
  }

  // ---------- 触摸手势 ----------
  function clearLong(){ if(longTimer){ clearTimeout(longTimer); longTimer=null; } }

  stage.addEventListener('touchstart', function(ev){
    ev.preventDefault();
    if(mode==='pull') return;   // 顶部下拉已由 document 捕获阶段接管
    if(ev.touches.length===1){
      var t=ev.touches[0];
      var p=toScreen(t.clientX,t.clientY);
      down={cx:t.clientX,cy:t.clientY,x:p.x,y:p.y,inside:p.inside,t:nowMs(),moved:false,dragging:false,lastX:p.x,lastY:p.y};
      two=null; mode='pending'; clearLong();
      if(p.inside && !rightMode){
        longTimer=setTimeout(function(){
          longTimer=null;
          if(mode==='pending' && down && !down.moved){
            mode='done';
            clearPendingClick();
            lastTap={t:0,cx:0,cy:0};
            send({type:'click',x:down.x,y:down.y,button:'right'});
            buzz(28); showToast('右键菜单',800);
          }
        },500);
      }
    } else if(ev.touches.length>=2){
      clearLong();
      if(down && down.dragging){
        send({type:'mouseup',x:down.lastX,y:down.lastY,button:'left'});
      }
      clearPendingClick();
      lastTap={t:0,cx:0,cy:0};
      down=null; pull=null;
      var a=ev.touches[0], b=ev.touches[1];
      two={y:(a.clientY+b.clientY)/2,x:(a.clientX+b.clientX)/2,acc:0,moved:false,t:nowMs()};
      mode='two';
    }
  }, {passive:false});

  stage.addEventListener('touchmove', function(ev){
    ev.preventDefault();
    if(mode==='pull') return;   // 顶部下拉阶段：仅由 document 捕获阶段处理，不发给电脑
    if(mode==='pending' && down && ev.touches.length===1){
      var t=ev.touches[0];
      if(Math.hypot(t.clientX-down.cx,t.clientY-down.cy)>10){
        clearLong();
        down.moved=true; down.dragging=true; mode='drag';
        send({type:'mousedown',x:down.x,y:down.y,button:'left'});
      }
    }
    if(mode==='drag' && down && ev.touches.length===1){
      var t1=ev.touches[0];
      var p1=toScreen(t1.clientX,t1.clientY);
      down.lastX=p1.x; down.lastY=p1.y;
      sendMove(p1.x,p1.y);
    } else if(mode==='two' && two && ev.touches.length>=2){
      var a=ev.touches[0], b=ev.touches[1];
      var my=(a.clientY+b.clientY)/2;
      var dy=my-two.y; two.y=my;
      two.acc+=dy;
      if(Math.abs(two.acc)>12) two.moved=true;
      var STEP=34;
      if(Math.abs(two.acc)>=STEP){
        var n=Math.trunc(two.acc/STEP);
        two.acc-=n*STEP;
        send({type:'wheel',delta:n});
      }
    }
  }, {passive:false});

  var twoEndTimer=null;
  function scheduleTwoEnd(){
    if(twoEndTimer) clearTimeout(twoEndTimer);
    twoEndTimer=setTimeout(function(){
      twoEndTimer=null;
      if(mode!=='two' || !two) return;
      if(!two.moved && nowMs()-two.t<420){
        var p=toScreen(two.x,two.y);
        if(p.inside){ send({type:'click',x:p.x,y:p.y,button:'right'}); buzz(24); showToast('右键菜单',800); }
      }
      mode='idle'; down=null; two=null;
    },90);
  }
  function finishTouch(ev){
    ev.preventDefault();
    if(ev.touches.length>0){
      // 还有手指在屏幕上：双指抬起一根后等另一根，稍后由 scheduleTwoEnd 判定
      if(mode==='two') scheduleTwoEnd();
      return;
    }
    clearLong();
    if(mode==='two' && two){
      scheduleTwoEnd();
      return;
    }
    if(twoEndTimer){ clearTimeout(twoEndTimer); twoEndTimer=null; }
    if(mode==='pull'){ pull=null; mode='idle'; return; }
    if(mode==='pending' && down){
      if(!down.moved && nowMs()-down.t<520){
        handleTap({x:down.x,y:down.y,inside:down.inside},down.cx,down.cy);
      } else if(down.moved && down.dragging){
        send({type:'mouseup',x:down.lastX,y:down.lastY,button:'left'});
      }
    } else if(mode==='drag' && down){
      send({type:'mouseup',x:down.lastX,y:down.lastY,button:'left'});
    }
    mode='idle'; down=null; two=null;
  }
  stage.addEventListener('touchend', finishTouch, {passive:false});
  stage.addEventListener('touchcancel', function(ev){
    ev.preventDefault();
    if(twoEndTimer){ clearTimeout(twoEndTimer); twoEndTimer=null; }
    clearLong();
    if(mode==='drag' && down){ send({type:'mouseup',x:down.lastX,y:down.lastY,button:'left'}); }
    mode='idle'; down=null; two=null;
  }, {passive:false});

  // ---------- 鼠标（桌面浏览器调试用） ----------
  stage.addEventListener('mousedown', function(ev){
    var p=toScreen(ev.clientX,ev.clientY);
    if(ev.button===0) send({type:'mousedown',x:p.x,y:p.y,button:'left'});
    else if(ev.button===2) send({type:'mousedown',x:p.x,y:p.y,button:'right'});
  });
  stage.addEventListener('mouseup', function(ev){
    var p=toScreen(ev.clientX,ev.clientY);
    if(ev.button===0) send({type:'mouseup',x:p.x,y:p.y,button:'left'});
    else if(ev.button===2) send({type:'mouseup',x:p.x,y:p.y,button:'right'});
  });
  stage.addEventListener('contextmenu', function(ev){ ev.preventDefault(); });
  stage.addEventListener('dblclick', function(ev){
    var p=toScreen(ev.clientX,ev.clientY);
    send({type:'dblclick',x:p.x,y:p.y,button:'left'});
  });
  stage.addEventListener('mousemove', function(ev){
    var t=nowMs(); if(t-mouseMoveAt<34) return; mouseMoveAt=t;
    var p=toScreen(ev.clientX,ev.clientY);
    send({type:'move',x:p.x,y:p.y});
  });
  stage.addEventListener('wheel', function(ev){
    send({type:'wheel',delta:ev.deltaY>0?-1:1});
    ev.preventDefault();
  }, {passive:false});

  // ---------- 键盘 / 工具按钮 ----------
  document.getElementById('btnKb').onclick=function(){
    var kb=document.getElementById('kb');
    var show=kb.style.display!=='block';
    kb.style.display=show?'block':'none';
    if(show){ kbInput.focus(); } else { kbInput.blur(); }
  };
  kbInput.addEventListener('keydown', function(ev){
    if(ev.isComposing) return;
    if(ev.key==='Enter'){
      var v=this.value;
      if(v){ send({type:'text',text:v}); } else { send({type:'key',key:'Backspace'}); }
      this.value=''; ev.preventDefault(); buzz(8);
    } else if(ev.key==='Backspace' && this.value===''){
      send({type:'key',key:'Backspace'}); ev.preventDefault();
    }
  });
  document.getElementById('btnKeys').onclick=function(){
    document.getElementById('keys').classList.toggle('show');
  };
  document.querySelectorAll('#keys button').forEach(function(b){
    b.onclick=function(){ send({type:'key',key:b.getAttribute('data-k')}); buzz(8); };
  });
  btnRight.onclick=function(){
    setRightMode(!rightMode);
    if(!rightMode) showToast('右键模式已关闭',800);
  };
  btnRot.onclick=function(){
    var order=['auto','0','90','270'];
    var i=order.indexOf(rotPref); if(i<0) i=0;
    rotPref=order[(i+1)%order.length];
    try{ localStorage.setItem('ph_rot',rotPref); }catch(e){}
    layout();
    showToast('旋转设置：'+(rotPref==='auto'?'自动（竖屏旋转铺满/横屏正常）':rotPref+'°'),1500);
  };
  btnFit.onclick=function(){
    fitMode=(fitMode==='cover')?'contain':'cover';
    try{ localStorage.setItem('ph_fit',fitMode); }catch(e){}
    layout();
    showToast(fitMode==='cover'?'铺满：画面填满屏幕，边缘会被裁掉':'适应：完整显示整个桌面，可能留黑边',1600);
  };
  btnExit.onclick=function(){
    if(APP && typeof phonehost.onExit === 'function'){ try{ phonehost.onExit(); return; }catch(e){} }
    try{ window[APP ? '_phonehostExit' : '__noop'] && window.__noop(); }catch(e){}
  };
  var hudEl=document.getElementById('hud');
  if(APP){
    APP_HUD.el=hudEl;
    appHudSet(true);   // 初始状态：工具栏可见并带 5.2s 自动收起计时，1.4s 后连接成功立即收起
    btnExit.style.display='inline-block';
    btnExit.onclick=function(){
      try{ if(typeof phonehost.onExit === 'function') phonehost.onExit(); }catch(e){}
    };
    document.documentElement.classList.add('appmode');
    // 连接后自动进入沉浸全屏：工具栏收起滑出顶部，画面上方完全不挡电脑屏幕
    function enterImmersive(thenHide){
      try{
        if(typeof phonehost.onFullscreen === 'function') phonehost.onFullscreen(true);
        if(typeof phonehost.onConnected === 'function') phonehost.onConnected();
      }catch(e){}
      if(thenHide) appHudSet(false);
    }
    setTimeout(function(){ enterImmersive(true); }, 1400);
    // 顶部细拉手：点一下也能展开工具栏（不想滑动时的备选）
    var pullTab=document.getElementById('pullTab');
    if(pullTab){
      pullTab.addEventListener('click', function(ev){
        ev.stopPropagation();
        if(!APP_HUD.open){ appHudSet(true); buzz(10); }
      });
    }
    // 工具栏展开时，从左/右滑或点屏幕画面也会收起（不干扰电脑点击：画面点击照常发送）
    // 工具栏内触摸：重置自动收起计时（操作工具栏期间不收起）；收起后画面区域触摸不再计时
    hudEl.addEventListener('touchstart', function(ev){ ev.stopPropagation(); if(APP_HUD.timer){ clearTimeout(APP_HUD.timer); APP_HUD.timer=null; } }, {passive:true});
    hudEl.addEventListener('touchend', function(ev){ ev.stopPropagation(); if(APP_HUD.open) appHudSchedule(); }, {passive:true});
    // 顶部下拉：在 document 捕获阶段统一识别（工具收起时从屏幕最顶部向下滑），不被 canvas/拉手抢走事件
    document.addEventListener('touchstart', function(ev){
      if(!APP_HUD.el || APP_HUD.open) return;
      if(ev.touches.length!==1) return;
      var t=ev.touches[0];
      if(t.clientY>PULL_START) return;
      var hd=document.getElementById('hud');
      if(hd && hd.contains(ev.target)) return;
      var pt=toScreen(t.clientX,t.clientY);
      var tabEl=document.getElementById('pullTab');
      pull={y0:t.clientY,id:t.identifier,moved:false,pt:pt,cx:t.clientX,cy:t.clientY,t:nowMs(),tab:!!(tabEl&&tabEl.contains(ev.target))};
      if(mode!=='pull'){ mode='pull'; clearLong(); clearPendingClick(); }
      down=null; two=null;
    }, {capture:true, passive:true});
    document.addEventListener('touchmove', function(ev){
      if(mode!=='pull' || !pull) return;
      for(var i=0;i<ev.touches.length;i++){
        var tt=ev.touches[i];
        if(tt.identifier!==pull.id) continue;
        var dy=tt.clientY-pull.y0;
        if(dy>6) pull.moved=true;
        if(dy>=PULL_SHOW){
          pull=null; mode='idle';
          appHudSet(true);
          buzz(12);
        }
        break;
      }
    }, {capture:true, passive:true});
    // 顶部轻点：点在拉手上＝展开工具栏（不发给电脑）；点在画面顶部其它位置＝照常单击电脑
    document.addEventListener('touchend', function(ev){
      if(mode!=='pull' || !pull) return;
      var pu=pull; pull=null; mode='idle';
      if(ev.touches.length>0) return;
      if(pu.tab || pu.moved){ appHudSet(true); buzz(10); return; }
      if(pu.pt && pu.pt.inside && nowMs()-pu.t<520){
        handleTap(pu.pt, pu.cx, pu.cy);
      }
    }, {capture:true, passive:true});
    document.addEventListener('touchcancel', function(ev){
      if(mode==='pull'){ pull=null; mode='idle'; }
    }, {capture:true, passive:true});
    // 旋转/切前台后如果工具栏开着，重新计时收起
    window.addEventListener('resize', function(){ if(APP_HUD.open) appHudSchedule(); });
  }
  btnFs.onclick=function(){
    var el=document.documentElement;
    if(!document.fullscreenElement){
      var req=el.requestFullscreen||el.webkitRequestFullscreen;
      if(!req){ showToast('当前浏览器不支持全屏',1200); return; }
      try{
        var pr=req.call(el);
        if(pr&&pr.then){
          pr.then(function(){
            try{ if(screen.orientation&&screen.orientation.lock){ screen.orientation.lock('landscape').catch(function(){}); } }catch(e){}
            setTimeout(layout,300); setTimeout(layout,800);
          }).catch(function(){ showToast('当前浏览器不支持全屏',1200); });
        }
      }catch(e){ showToast('当前浏览器不支持全屏',1200); }
    } else {
      try{ if(screen.orientation&&screen.orientation.unlock) screen.orientation.unlock(); }catch(e){}
      if(document.exitFullscreen) document.exitFullscreen();
    }
  };
  document.addEventListener('fullscreenchange', function(){ setTimeout(layout,200); setTimeout(layout,600); });

  // ---------- 视口变化 ----------
  window.addEventListener('resize', function(){ layout(); });
  window.addEventListener('orientationchange', function(){ setTimeout(layout,250); setTimeout(layout,600); });
  if(window.visualViewport){
    window.visualViewport.addEventListener('resize', function(){ layout(); });
  }

  // ---------- 投屏面板：手机/电脑直接在此控制电视（iframe 内是电脑端 /cast 投屏控制页） ----------
  var castOpen=false;
  function setCastOpen(on){
    castOpen=!!on;
    var w=document.getElementById('castWrap');
    var f=document.getElementById('castFrame');
    if(on){
      if(!f.getAttribute('src')){
        // 公网隧道下页面需要带访问令牌（?k=），iframe 同源同样要带，否则 403
        f.src='/cast?from=app'+(ACCESS_K?('&k='+encodeURIComponent(ACCESS_K)):'');
      }
      w.style.display='flex';
      if(APP_HUD.el){ appHudSet(true); }
    } else {
      w.style.display='none';
    }
  }
  var btnCast=document.getElementById('btnCast');
  if(btnCast){ btnCast.onclick=function(){ setCastOpen(true); }; }
  var btnCastClose=document.getElementById('btnCastClose');
  if(btnCastClose){ btnCastClose.onclick=function(){ setCastOpen(false); layout(); }; }
  // 投屏面板打开时：触摸事件不要穿透到电脑画面（stage 的手势会被 iframe 盖住，天然隔离；这里只显示/收起工具栏）
  document.addEventListener('keydown', function(ev){ if(ev.key==='Escape' && castOpen){ setCastOpen(false); } });
  // 调试/自动化测试用
  window.__ph={toScreen:toScreen, castOpen:function(){ return castOpen; }, layoutInfo:function(){ return L; }, state:function(){ return {sw:sw,sh:sh,rotPref:rotPref,fit:fitMode,rightMode:rightMode,app:!!APP,dpr:window.devicePixelRatio||1,hudHidden:document.getElementById('hud').classList.contains('hide')}; }, showHud:appHudSet};

  layout();
  connect();
})();
</script>
</body>
</html>
"""


class ReverseServer:
    """启动 /ws（二进制 JPEG 帧）+ 输入回传 + / 页面。在独立线程里跑 asyncio。"""

    def __init__(self, fps: int = 10, quality: int = 65, max_width: int = 1280,
                 auto_width: bool = True, max_width_cap: int = 2560,
                 on_frame_bytes=None, on_client=None, log=None,
                 bt_fps: int = 3, bt_quality: int = 58, bt_width: int = 1440):
        self.fps = max(1, min(30, int(fps)))
        self.quality = quality
        self.base_width = max(320, int(max_width))
        self.auto_width = bool(auto_width)
        self.max_width_cap = max(480, int(max_width_cap))
        self.on_frame_bytes = on_frame_bytes      # 回调：每帧字节数（给 UI 显示流量/帧率）
        self.on_client = on_client                # 回调：客户端数量变化
        self.log = log
        self.port = 8765
        self.ips: list[str] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._capturer: Optional[ScreenCapturer] = None
        self._injector = InputInjector()
        self._clients: Set = set()
        self._viewports: Dict[object, tuple] = {}
        self._ws_locks: Dict[object, asyncio.Lock] = {}   # 同一 ws 的发送互斥（帧 / RPC 响应）
        self._capture_lock = threading.Lock()
        self.running = False
        # 蓝牙清晰档：RFCOMM 实测持续吞吐约 60~70 KB/s（忙碌时 ~22 KB/s），推整屏 JPEG 只能压到很糊。
        # 改用 WebP 整帧（同观感体积约为 JPEG 4:4:4 的一半，小字锐利）+ 变化矩形增量补丁：
        #   · 画面静止不发帧        · 小变化（输入/光标/按钮）只发几 KB 补丁
        #   · 大变化（滚动/切窗）整帧重发（WebP），并让任何触控输入立即触发补丁，保证「清晰且跟手」。
        self._low_bw = False
        self.bt_fps = max(1, min(6, int(bt_fps)))
        self.bt_quality = max(30, min(85, int(bt_quality)))
        self.bt_width = max(480, min(1920, int(bt_width)))
        self.bt_tile = 64
        self.bt_max_frame = 64 * 1024   # 蓝牙档整帧字节上限（超过就降一点画质重编码一次）
        self.bt_bps = 44 * 1024         # 蓝牙字节预算（实测 RFCOMM 约 60~70 KB/s，留余量给输入与补丁）
        self.bt_patch_max = 24 * 1024   # 单次补丁包字节上限：超过则改发整帧
        self._bt_q = float(self.bt_quality)   # 当前生效的画质（随整帧大小自适应，35~bt_quality）
        self._frame_wake: Optional[asyncio.Event] = None
        self._last_frames: Dict[object, bytes] = {}   # 非蓝牙档：最近一次整帧
        self._last_ref: Dict[object, Image.Image] = {}  # 蓝牙档：客户端已显示的画面（用于差分）
        self._burst: Set = set()     # 刚收到输入、允许立刻补发一帧的客户端
        # 公网隧道客户端（经 serveo / pinggy / cloudflared 等转发）：
        # 实测 serveo 下行只有 ~17KB/s，如果还按局域网 10fps × 67KB 猛推，ssh 通道缓冲里
        # 会积压几分钟前的旧帧 —— 手机上看电脑界面操作了（输入上行很快），但画面永远停在旧帧。
        # 处理：① 页面每画完一帧回 ack；② 服务端按 ack 限制在途帧数（超过 1 帧就先不抓新帧）；
        #       ③ 公网客户端自动走低带宽清晰档（WebP 整帧 + 变化区域 PHU1 增量补丁 + 字节预算）。
        self._tunnel_clients: Set = set()
        self._inflight: Dict[object, int] = {}   # 已发送但尚未收到 ack 的帧数
        self._inflight_at: Dict[object, float] = {}  # 在途帧的发送时间（超时兜底重启用）
        self._ack_seen: Set = set()              # 回过 ack 的客户端
        self._no_ack: Set = set()                # 一直不回 ack 的客户端（旧缓存页面）：跳过 ack 门控，仍走低带宽预算
        self.tun_width = 1000
        self.tun_quality = 54
        self.tun_fps = 3
        self.tun_bps = 22 * 1024
        self.tun_max_frame = 28 * 1024
        self.tun_patch_max = 16 * 1024
        self._tun_q = float(self.tun_quality)
        # 隧道档自适应画质/分辨率：按页面 ack 测真实下行吞吐（EWMA），
        # 带宽够就升清晰度、不够就降，避免固定的 1280px/q55 在慢隧道上每次都卡 1s+ 拖大操作延迟。
        # 注意：小补丁（几百字节）的 bytes/rtt 主要反映「一次 ack 往返的固定延迟」，不是带宽，
        # 所以另外用「同一时间窗内所有 ack 的总字节数 / 总耗时」估算吞吐，避免把快网误判成慢网。
        self._tun_rtt: Dict[object, float] = {}     # 最近一次「发帧 → 收到 ack」的往返耗时（s）
        self._tun_base_rtt: Dict[object, float] = {}  # 小包（补丁）的最小 RTT ≈ 网络+解码固定开销
        self._tun_last_full: Dict[object, float] = {}  # 上一次发整帧的时间（定期重发整帧重新测带宽）
        self._tun_bps_at: Dict[object, float] = {}  # 最近一次 ack 的实测吞吐（字节/秒，瞬时）
        self._tun_bps_ew: Dict[object, float] = {}  # 下行吞吐 EWMA（字节/秒，用整帧样本更新）
        self._tun_sent: Dict[object, Deque[tuple]] = {}  # ws -> deque[(发送时间, 字节数, 是否整帧)]
        # 管道化在途队列：一帧的 ack 往返 RTT 实测 ~0.8s（serveo 公网），串行「发 1 帧等 1 个 ack」
        # 会被 RTT 而不是带宽卡死（小补丁只有几百字节）。改成：补丁这类小包允许最多 4 帧在途，
        # 整帧（大包、且覆盖全屏）仍只允许 1 帧在途（避免大帧堆积变回旧帧延迟）；
        # 输入点击/拖动/按键触发 `_burst` 时可绕开窗口立刻补发一帧，不等 RTT。
        self._tun_pipe_max = 4
        self._tun_pipe_bytes = 24 * 1024     # 在途字节上限（补丁几百字节×4 不超）
        self._tun_pending: Dict[object, Deque[tuple]] = {}  # ws -> 在途帧 (字节数, 是否整帧) 队列（FIFO 对应 ack 顺序）
        self._tun_last_adjust: float = 0.0
        self._frame_times: List[float] = []         # 最近 8s 的帧发送时间（算实际 fps / 吞吐给日志）
        # 公网访问令牌：仅当启用「远程访问（公网）」时设置。带公网隧道代理头的请求必须带 ?k=<token>，
        # 否则 403；局域网直连 / USB / 蓝牙（无代理头）保持原来的免密体验。
        self.access_token: str = ""

    # ------------------------------------------------------------------ 访问鉴权
    @staticmethod
    def _via_public_proxy(request) -> bool:
        """请求是否来自公网隧道（serveo / localhost.run / pinggy / cloudflared 都会带这些头）。"""
        h = request.headers
        for k in ("X-Forwarded-For", "X-Real-Ip", "X-Forwarded-Proto", "Cf-Connecting-Ip",
                  "Cf-Ray", "Serveo-Agent-Ip"):
            try:
                if h.get(k):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    @staticmethod
    def _token_from_path(path: str) -> str:
        _, _, query = path.partition("?")
        for part in query.split("&"):
            if part.startswith("k="):
                return part[2:]
        return ""

    def _set_bt_profile(self, width: int, quality: int, fps: int, kbps: int):
        """蓝牙实际带宽自适应（由页面层根据蓝牙连接质量调用）：画面宽度/质量/帧率/字节预算。"""
        self.bt_width = max(480, min(1920, int(width)))
        self.bt_quality = max(30, min(85, int(quality)))
        self.bt_fps = max(1, min(6, int(fps)))
        self.bt_bps = max(8 * 1024, int(kbps) * 1024)
        self._bt_q = float(self.bt_quality)
        loop, wake = self._loop, self._frame_wake
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._apply_mode_locked)
                if wake is not None:
                    loop.call_soon_threadsafe(wake.set)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 生命周期
    def start(self, port: int = 8765) -> bool:
        if self.running:
            return True
        self.port = int(port)
        self._stop_event = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        # 等端口就绪
        for _ in range(60):
            time.sleep(0.05)
            if self._port_open(self.port):
                return True
        return self.running

    def stop(self):
        self.running = False
        loop = self._loop
        if loop and self._stop_event is not None:
            try:
                loop.call_soon_threadsafe(self._stop_event.set)
            except Exception:  # noqa: BLE001
                pass
        if self._thread:
            self._thread.join(timeout=3)
        self._thread = None
        if self._capturer:
            self._capturer.close()
            self._capturer = None

    @staticmethod
    def _port_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 线程主循环
    def _run(self):
        try:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._serve())
        except Exception as e:  # noqa: BLE001
            self._emit(f"反向服务异常：{e}")
        finally:
            self.running = False

    def _emit(self, text: str):
        if self.log:
            try:
                self.log(text)
            except Exception:  # noqa: BLE001
                pass

    async def _serve(self):
        self._stop_event = asyncio.Event()
        self._frame_wake = asyncio.Event()
        self._capturer = ScreenCapturer(max_width=self.base_width, quality=self.quality)
        self.ips = local_ips()
        self._emit(f"服务已启动：http://{self.ips[0] if self.ips else '127.0.0.1'}:{self.port}")
        async with serve(
            self._handler,
            host="0.0.0.0",
            port=self.port,
            process_request=self._process_request,
            max_size=2 ** 20,
            ping_interval=None,
        ) as server:
            self.running = True
            await self._stop_event.wait()
            server.close()
        # 清理
        for ws in list(self._clients):
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()
        self._viewports.clear()

    # ------------------------------------------------------------------ HTTP 页面
    def _deny_public(self, request) -> Optional[Response]:
        """公网请求必须带正确的访问令牌；返回 403 响应表示拒绝，返回 None 表示放行。"""
        tok = self.access_token
        if not tok or not self._via_public_proxy(request):
            return None
        path = request.path or ""
        base = path.split("?", 1)[0]
        if base in ("/robots.txt",):
            return None
        got = self._token_from_path(path)
        if got == tok:
            return None
        body = b"403 Forbidden: access denied (missing or invalid access key)\n"
        headers = Headers()
        headers["Content-Type"] = "text/plain; charset=utf-8"
        headers["Content-Length"] = str(len(body))
        headers["Cache-Control"] = "no-store"
        return Response(403, "Forbidden", headers, body)

    # ------------------------------------------------------------------ 投屏代理（/cast → CastServer）
    @staticmethod
    def _cast_http(method: str, path: str, headers: Optional[Dict[str, str]] = None,
                   body: bytes = b""):
        """把一次 /cast* 请求同步转发到本机 CastServer（127.0.0.1:8654），返回 (状态码, 头列表, 响应字节)。"""
        import http.client

        method = (method or "GET").upper()
        if method not in ("GET", "POST", "HEAD"):
            method = "GET"
        http_headers: Dict[str, str] = {}
        for k, v in (headers or {}).items():
            if str(k).lower() in ("content-length", "transfer-encoding", "connection", "host"):
                continue
            http_headers[str(k)] = str(v)
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", CAST_PROXY_PORT, timeout=120.0)
            data = body if method == "POST" else None
            conn.request(method, path, body=data, headers=http_headers)
            resp = conn.getresponse()
            out = resp.read()
            return resp.status, resp.getheaders(), out
        except Exception as e:  # noqa: BLE001
            fail = json.dumps({"ok": False, "error": f"投屏服务未启动或不可达：{e}"},
                              ensure_ascii=False).encode("utf-8")
            return 502, [("Content-Type", "application/json; charset=utf-8")], fail
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    async def _proxy_cast(self, request):
        """把「电视投屏」iframe 的 /cast* GET 请求（页面 / 状态 / 视频 Range）转发到本机 CastServer。

        POST 带请求体的部分由 websockets 库拒绝（它认为握手请求没有 body），
        所以页内 POST 改走同一条 WebSocket 的 `cast_req` RPC（见 `_cast_rpc`）。
        """
        path = request.path or "/cast"
        headers: Dict[str, str] = {}
        try:
            for k, v in request.headers.raw_items():
                headers[k] = v
        except Exception:  # noqa: BLE001
            pass
        loop = asyncio.get_event_loop()
        code, hdr_list, data = await loop.run_in_executor(
            None, self._cast_http, getattr(request, "method", "GET") or "GET", path, headers, b"")
        h = Headers()
        for k, v in (hdr_list or []):
            kl = str(k).lower()
            if kl in ("transfer-encoding", "connection", "content-length", "content-encoding"):
                continue
            h[k] = str(v)
        if "Content-Type" not in h:
            h["Content-Type"] = "application/json; charset=utf-8"
        h["Content-Length"] = str(len(data))
        h["Cache-Control"] = "no-store"
        return Response(code, "OK" if code < 400 else "Error", h, data)

    async def _cast_rpc(self, ws, msg):
        """页面内 `__phCastRpc` 发来的投屏控制 RPC：在后台线程转发给 CastServer，再把响应文本发回。"""
        rid = msg.get("id")
        try:
            raw = msg.get("body") or ""
            body = base64.b64decode(raw) if raw else b""
        except Exception:  # noqa: BLE001
            body = b""
        headers = msg.get("headers") if isinstance(msg.get("headers"), dict) else {}
        loop = asyncio.get_event_loop()
        try:
            code, _h, data = await loop.run_in_executor(
                None, self._cast_http, str(msg.get("method") or "GET"),
                str(msg.get("path") or "/cast"), headers, body)
            text = data.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            code, text = 502, json.dumps({"ok": False, "error": f"投屏服务异常：{e}"},
                                         ensure_ascii=False)
        payload = json.dumps({"type": "cast_res", "id": rid, "status": code, "text": text},
                             ensure_ascii=False)
        try:
            async with self._ws_lock(ws):
                await asyncio.wait_for(ws.send(payload), timeout=15.0)
        except Exception:  # noqa: BLE001
            pass

    def _ws_lock(self, ws) -> asyncio.Lock:
        """同一 WebSocket 的发送互斥锁（websockets 17 的 send 不能并发调用）。"""
        lock = self._ws_locks.get(ws)
        if lock is None:
            lock = asyncio.Lock()
            self._ws_locks[ws] = lock
        return lock

    async def _process_request(self, connection, request):
        denied = self._deny_public(request)
        if denied is not None:
            return denied
        base = (request.path or "").split("?", 1)[0]
        if base == "/cast" or base.startswith("/cast/"):
            return await self._proxy_cast(request)
        if base in ("/", "/index.html"):
            body = PAGE.encode("utf-8")
            headers = Headers()
            headers["Content-Type"] = "text/html; charset=utf-8"
            headers["Cache-Control"] = "no-store"
            headers["Content-Length"] = str(len(body))
            return Response(200, "OK", headers, body)
        if base == "/favicon.ico":
            return Response(204, "No Content", Headers(), b"")
        return None  # 其余路径走 WebSocket 升级

    # ------------------------------------------------------------------ WS 处理
    async def _handler(self, websocket):
        path = ""
        try:
            path = getattr(websocket.request, "path", "") or ""
        except Exception:  # noqa: BLE001
            path = ""
        tok = self.access_token
        req = getattr(websocket, "request", None)
        if tok and req is not None and self._via_public_proxy(req) and self._token_from_path(path) != tok:
            # 公网隧道来的 WebSocket 必须带正确令牌；局域网 / USB / 蓝牙直连不受影响
            try:
                await websocket.close(1008, "bad key")
            except Exception:  # noqa: BLE001
                pass
            return
        # 公网隧道客户端：serveo/pinggy/cloudflared 下行带宽很小（实测 serveo ~17KB/s），
        # 自动切低带宽清晰档 + ack 窗口，避免旧帧在隧道里积压导致手机画面不更新
        is_tunnel = bool(req is not None and self._via_public_proxy(req))
        if is_tunnel:
            self._tunnel_clients.add(websocket)
            self._no_ack.discard(websocket)
            self._inflight[websocket] = 0
            self._inflight_at[websocket] = 0.0
            self._tun_pending[websocket] = deque()
            self._tun_sent[websocket] = deque()
            self._emit(f"## 检测到公网隧道客户端：已切换低带宽清晰档（{self.tun_width}px WebP + 增量更新，ack 流控）")
            self._recalc_width()
            self.wake_frame()
        self._clients.add(websocket)
        self._notify_clients()
        if self._frame_wake is not None:
            self._frame_wake.set()
        # 发送屏幕尺寸
        try:
            w, h = self._capturer.screen_size() if self._capturer else (1920, 1080)
            async with self._ws_lock(websocket):
                await websocket.send(json.dumps({"type": "size", "w": w, "h": h}))
        except Exception:  # noqa: BLE001
            pass
        sender = asyncio.create_task(self._send_loop(websocket))
        try:
            async for raw in websocket:
                self._handle_input(raw, websocket)
        except Exception:  # noqa: BLE001
            pass
        finally:
            sender.cancel()
            self._clients.discard(websocket)
            self._viewports.pop(websocket, None)
            self._last_frames.pop(websocket, None)
            self._last_ref.pop(websocket, None)
            self._burst.discard(websocket)
            self._tunnel_clients.discard(websocket)
            self._inflight.pop(websocket, None)
            self._inflight_at.pop(websocket, None)
            self._ack_seen.discard(websocket)
            self._no_ack.discard(websocket)
            self._tun_rtt.pop(websocket, None)
            self._tun_base_rtt.pop(websocket, None)
            self._tun_last_full.pop(websocket, None)
            self._tun_bps_at.pop(websocket, None)
            self._tun_bps_ew.pop(websocket, None)
            self._tun_sent.pop(websocket, None)
            self._tun_pending.pop(websocket, None)
            self._ws_locks.pop(websocket, None)
            self._recalc_width()
            if self._frame_wake is not None:
                self._frame_wake.set()
            self._notify_clients()

    def _notify_clients(self):
        if self.on_client:
            try:
                self.on_client(len(self._clients))
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 蓝牙低带宽档
    def set_low_bandwidth(self, on: bool):
        """蓝牙隧道连上/断开时由外部调用：切换蓝牙清晰档（WebP 整帧 + 变化区域增量补丁，清晰且跟手）。"""
        on = bool(on)
        if on == self._low_bw:
            return
        self._low_bw = on
        loop, wake = self._loop, self._frame_wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(self._apply_mode_locked)
                loop.call_soon_threadsafe(wake.set)
            except Exception:  # noqa: BLE001
                pass
        if on:
            self._emit(f"## 已切换到蓝牙清晰档：{self.bt_width}px WebP + 变化区域增量更新，静止不占带宽")
        else:
            self._emit("## 已退出蓝牙清晰档：恢复原画面设置")

    def _apply_mode_locked(self):
        """在事件循环线程内应用当前档位的抓屏参数。"""
        cap = self._capturer
        if not cap:
            return
        with self._capture_lock:
            if self._low_bw:
                cap.quality = int(round(self._bt_q))
            else:
                cap.quality = max(30, min(95, int(self.quality)))
        self._recalc_width()

    def wake_frame(self):
        """有新的用户输入 / 新客户端时唤醒发送循环，让画面尽快刷新。"""
        loop, wake = self._loop, self._frame_wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except Exception:  # noqa: BLE001
                pass

    async def _send_loop(self, websocket):
        loop = asyncio.get_event_loop()
        next_ok = 0.0        # 令牌桶：下一帧最早可发送的时间（低带宽档用）
        while True:
            t0 = time.time()
            try:
                # 先看连接是否已被大量待发送数据堵住（低带宽隧道带宽很小）：
                # 堵住时本轮直接跳过抓屏/发送，绝不把旧帧排进队列——这是输入延迟十几秒的根源
                backlog = self._send_backlog(websocket)
                if backlog > self._max_backlog(websocket):
                    await asyncio.sleep(0.05)
                    continue
                tunnel = websocket in self._tunnel_clients
                low = self._low_bw or tunnel
                # 公网隧道客户端：页面每画完一帧会回 ack；用「在途帧」窗口做流控：
                #   · 整帧（大包）在途只允许 1 帧；补丁（小包）最多 2 帧在途（管道化，摊薄公网 RTT）
                #   · 窗口满了就等 ack（ack 一到 wake_frame 立刻唤醒）；超时 3s 放行丢旧帧
                ack_gate = tunnel and (websocket not in self._no_ack)
                n_in = self._inflight.get(websocket, 0)
                pend_q = self._tun_pending.get(websocket) or ()
                pend_bytes = sum(b for b, _f in pend_q)
                in_flight_full = any(f for _b, f in pend_q)
                pipe_full = (n_in >= 1 and (in_flight_full or n_in >= self._tun_pipe_max
                                            or pend_bytes > self._tun_pipe_bytes))
                # 用户刚操作过（点击/拖动/按键）时绕开在途窗口：补丁只有几百字节，
                # 多插一帧不会堵住隧道，却能让「点一下 → 画面反馈」少等一个完整 RTT（~0.3~0.8s）
                if ack_gate and pipe_full and not self._take_input_burst(websocket):
                    waited = time.time() - self._inflight_at.get(websocket, 0.0)
                    if waited <= 3.0:
                        # ack 一到会被 wake_frame 唤醒，不必傻等满 0.05s
                        await self._wait_next_frame(low, t0, 0.03, tun=tunnel)
                        continue
                    if websocket in self._ack_seen:
                        # 见过 ack 但这次慢了（手机渲染慢/网络抖动）：最多等 3s，之后丢弃在途、
                        # 放行下一帧；参考帧清空，下一帧改发整帧，避免基于「没确认的旧画面」做补丁
                        self._inflight[websocket] = 0
                        self._tun_pending[websocket] = deque()
                        self._tun_sent[websocket] = deque()
                        self._last_ref.pop(websocket, None)
                    elif waited > 6.0:
                        # 6s 内从未回 ack：页面可能是旧的/被缓存 —— 不再门控，仅按字节预算限速
                        self._no_ack.add(websocket)
                        self._inflight[websocket] = 0
                        self._tun_pending[websocket] = deque()
                        self._tun_sent[websocket] = deque()
                        self._last_ref.pop(websocket, None)
                    else:
                        await self._wait_next_frame(low, t0, 0.03, tun=tunnel)
                        continue
                # ack 门控生效时不再叠加令牌桶预算：ack 只在一帧完整到达并画完后才回来，
                # 天然就是「按真实下行速度」的流控；只有无 ack 的客户端才用字节预算限速
                use_budget = (not ack_gate)
                if low:
                    bps = self.tun_bps if tunnel else self.bt_bps
                    # 低带宽清晰档：只抓图（不预编码整帧，省 CPU），先与客户端当前画面做差分
                    img = await loop.run_in_executor(None, self._capture_image)
                    payload = None
                    if img is not None:
                        prev = self._last_ref.get(websocket)
                        # 公网隧道下每隔 ~14s 主动重发一次整帧，重新测一次真实带宽（网络变好后能自动升档）；
                        # 只有当前没有在途帧时才探，免得大帧堵住后面的补丁
                        if (tunnel and prev is not None and ack_gate
                                and time.time() - self._tun_last_full.get(websocket, 0.0) > 18.0
                                and time.time() - self._tun_last_adjust > 8.0
                                and self._inflight.get(websocket, 0) == 0):
                            prev = None
                            self._last_ref.pop(websocket, None)
                        if prev is None or prev.size != img.size:
                            # 首个客户端 / 分辨率变化：必须发整帧（WebP）
                            payload = await loop.run_in_executor(None, self._encode_full, img, tunnel)
                        else:
                            # 与上一帧比对：只编码变化的 64px 块，拼成 PHU1 补丁
                            patch = await loop.run_in_executor(None, self._build_patch, prev, img, tunnel)
                            if patch is None:
                                # 画面无变化：不发任何东西（省下全部带宽给输入）
                                await self._wait_next_frame(low, t0, tun=tunnel)
                                continue
                            if patch == b"__FULL__":
                                # 变化太大（滚动/切窗）或补丁超预算：整帧重发 WebP
                                payload = await loop.run_in_executor(None, self._encode_full, img, tunnel)
                            else:
                                payload = patch
                        # 带宽预算：按实测吞吐限速；用户刚操作过则立即出一包（不等预算）
                        now = time.time()
                        if use_budget and now < next_ok and not self._take_input_burst(websocket):
                            await self._wait_next_frame(low, t0, min(next_ok - now, 0.25), tun=tunnel)
                            continue
                        if use_budget:
                            next_ok = max(now, next_ok) + len(payload) / float(bps)
                    if payload and img is not None:
                        # 发送前记下时间与大小（ack 回来后据此算 RTT 与实测吞吐）；
                        # 只有发送成功才真正入队，避免发超时失败后在队列里留下过期项
                        is_full = bool(payload[:4] != b"PHU1")
                        t_send = time.time()
                        # 低带宽档发送带超时：发不出去就丢掉这一包（下一包是最新的），避免阻塞输入
                        try:
                            # 与「投屏」RPC 的响应共用一把发送锁，避免 websockets 17 并发 send 报错
                            lock = self._ws_lock(websocket)
                            async with lock:
                                await asyncio.wait_for(websocket.send(payload), timeout=2.0)
                        except asyncio.TimeoutError:
                            if self._send_backlog(websocket) > 256 * 1024:
                                try:
                                    await websocket.close()
                                except Exception:  # noqa: BLE001
                                    pass
                                return
                            # 这包没发出去：清掉参考帧，下一轮改发整帧，避免客户端画面局部过期
                            self._last_ref.pop(websocket, None)
                            await self._wait_next_frame(low, t0, tun=tunnel)
                            continue
                        # 发送成功后才更新参考帧（客户端画面已与 img 一致）
                        self._last_ref[websocket] = img
                        if tunnel:
                            self._tun_sent.setdefault(websocket, deque()).append((t_send, len(payload), is_full))
                            if self._inflight.get(websocket, 0) == 0:
                                # 记录最早一帧的发送时间（门控超时从「最早在途帧」算起）
                                self._inflight_at[websocket] = t_send
                            self._inflight[websocket] = self._inflight.get(websocket, 0) + 1
                            self._tun_pending.setdefault(websocket, deque()).append((len(payload), is_full))
                            if is_full:
                                self._tun_last_full[websocket] = time.time()
                        if self.on_frame_bytes:
                            try:
                                self.on_frame_bytes(len(payload))
                            except Exception:  # noqa: BLE001
                                pass
                else:
                    frame = await loop.run_in_executor(None, self._capture_jpeg)
                    if frame:
                        lock = self._ws_lock(websocket)
                        async with lock:
                            await websocket.send(frame)
                        if self.on_frame_bytes:
                            try:
                                self.on_frame_bytes(len(frame))
                            except Exception:  # noqa: BLE001
                                pass
                if ack_gate:
                    # ack 门控下不再按 fps 节流：等 ack 本身就是节流（一帧画完才发下一帧）。
                    # 旧代码还额外 sleep 满 1/fps 才检查 ack，等于每帧白等 0.25~0.5s → 点一下要顿一下；
                    # 直接 continue，ack 一到（wake_frame）立刻抓新画面发出去，操作反馈最快。
                    continue
                await self._wait_next_frame(low, t0, tun=tunnel)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                await asyncio.sleep(0.2)

    # ------------------------------------------------------------------ 隧道自适应画质
    def _tun_on_ack(self, ws, now: float = None):
        """收到页面 ack：弹出在途队首，并用「发送→ack」耗时估算真实下行吞吐。"""
        now = time.time() if now is None else now
        n_in = self._inflight.get(ws, 0)
        self._inflight[ws] = max(0, n_in - 1)
        if self._inflight[ws] == 0:
            self._inflight_at[ws] = 0.0
        self._ack_seen.add(ws)
        q = self._tun_sent.get(ws)
        if not q:
            self._tun_pending.pop(ws, None)
            return
        sent = q.popleft()
        pq = self._tun_pending.get(ws)
        if pq:
            pq.popleft()
            if not pq:
                self._tun_pending.pop(ws, None)
        t_sent, nbytes, is_full = sent
        rtt = max(0.01, now - t_sent)
        self._tun_rtt[ws] = rtt
        if not is_full and nbytes <= 4096:
            # 小补丁的 ack 耗时基本就是「固定往返+解码渲染」开销，取最小值作基线
            b = self._tun_base_rtt.get(ws)
            self._tun_base_rtt[ws] = rtt if b is None else min(b, rtt)
        # 吞吐估算只用「整帧」样本：补丁只有几百字节，bytes/rtt 完全被固定 RTT 主导，
        # 用它算带宽会把正常网络误判成 1KB/s（之前确实发生过）。
        # 整帧传输耗时 ≈ rtt - 基线RTT；拿不到基线时按 rtt 的 70% 估。
        if is_full and nbytes >= 6 * 1024:
            base = self._tun_base_rtt.get(ws) or (rtt * 0.3)
            tx = max(0.15, rtt - base)
            inst = (nbytes / tx) * 0.6   # 0.6 安全系数：rtt 只测到「首字节到 ack」，持续吞吐通常更低
            old = self._tun_bps_ew.get(ws)
            self._tun_bps_ew[ws] = inst if old is None else (old * 0.5 + inst * 0.5)
            self._tun_bps_at[ws] = inst
        self._frame_times.append(now)
        if len(self._frame_times) > 64:
            del self._frame_times[: len(self._frame_times) - 64]
        self._tun_adjust(now)

    def _tun_adjust(self, now: float = None):
        """按实测吞吐调整隧道档位：带宽越小 → 画面越小，把「一帧往返」压下来。"""
        now = time.time() if now is None else now
        ew = [v for ws, v in self._tun_bps_ew.items() if ws in self._tunnel_clients]
        if not ew:
            return
        if now - self._tun_last_adjust < 3.0:
            return
        bps = min(ew)                            # 取最慢的隧道客户端，保证所有人都跟手
        self._tun_last_adjust = now
        if bps < 12 * 1024:
            # 很慢（<12KB/s）：整屏控制在 800px/约 18KB，一帧 ~1.5s 内画完
            width, q, fps, maxf, maxp = 800, 46, 2, 20 * 1024, 12 * 1024
        elif bps < 24 * 1024:
            width, q, fps, maxf, maxp = 1000, 52, 3, 28 * 1024, 16 * 1024
        elif bps < 48 * 1024:
            width, q, fps, maxf, maxp = 1152, 56, 4, 36 * 1024, 20 * 1024
        else:
            # 上限 1280px：更大的整帧会长时间占住隧道，反而把操作反馈拖慢
            width, q, fps, maxf, maxp = 1280, 60, 4, 44 * 1024, 24 * 1024
        changed = (width, q, fps, maxf, maxp) != (
            self.tun_width, self.tun_quality, self.tun_fps, self.tun_max_frame, self.tun_patch_max)
        if not changed:
            return
        self.tun_width = width
        self.tun_quality = q
        self._tun_q = float(q)                   # 重新以新基准起步（之前可能被降过）
        self.tun_fps = fps
        self.tun_max_frame = maxf
        self.tun_patch_max = maxp
        self._recalc_width()
        self._emit(f"## 公网隧道实测下行约 {bps / 1024:.0f} KB/s：画面 {width}px / 质量 {q} / {fps} fps（按带宽自适应，让一帧尽快画完、操作不拖沓）")

    def _take_input_burst(self, websocket) -> bool:
        """用户刚点了/拖了/按了键：允许立刻发一帧最新画面（不受字节预算等待），保证操作有即时反馈。"""
        try:
            if websocket in self._burst:
                self._burst.discard(websocket)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    async def _wait_next_frame(self, low: bool, t0: float, at_most: float = None, tun: bool = False):
        fps = (self.tun_fps if tun else self.bt_fps) if low else self.fps
        interval = 1.0 / max(1, fps)
        remain = interval - (time.time() - t0)
        if at_most is not None:
            remain = min(remain, at_most)
        wake = self._frame_wake
        if wake is None:
            await asyncio.sleep(max(0.02, remain))
            return
        try:
            await asyncio.wait_for(wake.wait(), timeout=max(0.02, remain))
        except asyncio.TimeoutError:
            pass
        finally:
            wake.clear()

    @staticmethod
    def _send_backlog(websocket) -> int:
        try:
            transport = websocket.transport  # type: ignore[attr-defined]
            if transport is not None:
                return int(transport.get_write_buffer_size())
        except Exception:  # noqa: BLE001
            pass
        return 0

    def _max_backlog(self, websocket=None) -> int:
        if websocket is not None and websocket in self._tunnel_clients:
            return 48 * 1024
        return 48 * 1024 if self._low_bw else 2 * 1024 * 1024

    def _capture_jpeg(self) -> bytes:
        with self._capture_lock:
            if not self._capturer:
                return b""
            return self._capturer.capture_jpeg()

    def _capture_image(self):
        """蓝牙档抓一帧 PIL 图像（不编码）。失败返回 None。"""
        with self._capture_lock:
            cap = self._capturer
            if not cap:
                return None
            try:
                return cap.capture_image()
            except Exception:  # noqa: BLE001
                return None

    def _encode_full(self, img, tunnel: bool = False) -> bytes:
        """编码整帧 WebP（按当前基准画质）；超过上限时自动降质重编码。"""
        try:
            base_q = self.tun_quality if tunnel else self.bt_quality
            max_frame = self.tun_max_frame if tunnel else self.bt_max_frame
            cur_q = self._tun_q if tunnel else self._bt_q
            q = max(30, int(round(cur_q)))
            out = self._encode_webp(img, q)
            while len(out) > max_frame and q > 30:
                q = max(30, q - 6)
                out = self._encode_webp(img, q)
            if q < int(round(cur_q)):
                self._tun_q = max(30.0, float(q)) if tunnel else self._tun_q
                self._bt_q = max(35.0, float(q)) if not tunnel else self._bt_q
            elif len(out) < max_frame * 0.5 and cur_q < base_q:
                # 整帧很小（画面简单）：画质逐步回升到基准
                nq = min(float(base_q), cur_q + 1.0)
                if tunnel:
                    self._tun_q = nq
                else:
                    self._bt_q = nq
            return out
        except Exception:  # noqa: BLE001
            return self._encode_webp(img, max(30, int(round(self._tun_q if tunnel else self._bt_q))))

    @staticmethod
    def _encode_webp(img, q: int) -> bytes:
        b = io.BytesIO()
        img.save(b, "WEBP", quality=int(q), method=2)
        return b.getvalue()

    @staticmethod
    def _changed_rects(prev: Image.Image, cur: Image.Image, tile: int, thr: float = 2.5):
        """按 tile×tile 块比较灰度差，返回变化块坐标列表 [(tx0, ty0, tx1, ty1), ...]（块坐标，含端点）和是否全屏变化。"""
        w, h = cur.size
        tx = (w + tile - 1) // tile
        ty = (h + tile - 1) // tile
        try:
            d = ImageChops.difference(prev.convert("L"), cur.convert("L"))
            g = d.resize((tx, ty), Image.BOX)
            vals = g.tobytes()
        except Exception:  # noqa: BLE001
            return [(0, 0, tx - 1, ty - 1)], True
        changed = [v > thr for v in vals]
        n = sum(changed)
        if n == 0:
            return [], False
        if n > tx * ty * 0.55:
            return [(0, 0, tx - 1, ty - 1)], True
        # 贪心合并成矩形（向右、向下扩展）
        used = [False] * (tx * ty)
        rects = []
        total_area = 0
        for y in range(ty):
            row = y * tx
            for x in range(tx):
                i = row + x
                if not changed[i] or used[i]:
                    continue
                x2 = x
                while x2 + 1 < tx and changed[row + x2 + 1] and not used[row + x2 + 1]:
                    x2 += 1
                y2 = y
                while y2 + 1 < ty:
                    nr = (y2 + 1) * tx
                    ok = True
                    for xx in range(x, x2 + 1):
                        j = nr + xx
                        if not changed[j] or used[j]:
                            ok = False
                            break
                    if not ok:
                        break
                    y2 += 1
                for yy in range(y, y2 + 1):
                    base = yy * tx
                    for xx in range(x, x2 + 1):
                        used[base + xx] = True
                total_area += (x2 - x + 1) * (y2 - y + 1)
                rects.append((x, y, x2, y2))
        return rects, total_area > tx * ty * 0.5

    def _build_patch(self, prev: Image.Image, cur: Image.Image, tunnel: bool = False):
        """比较 prev/cur，返回：
        - None          : 画面没变，不需要发送
        - b"__FULL__"   : 变化太大 / 补丁超预算，应由调用方改发整帧 WebP
        - bytes         : PHU1 补丁包（多个变化矩形的小 WebP）
        """
        try:
            tile = self.bt_tile
            rects, too_big = self._changed_rects(prev, cur, tile)
            if not rects:
                return None
            if too_big:
                return b"__FULL__"
            w, h = cur.size
            cur_q = self._tun_q if tunnel else self._bt_q
            q = max(30, int(round(cur_q)))
            patch_max = self.tun_patch_max if tunnel else self.bt_patch_max
            blobs = []
            for (tx0, ty0, tx1, ty1) in rects:
                x = tx0 * tile
                y = ty0 * tile
                rw = min((tx1 - tx0 + 1) * tile, w - x)
                rh = min((ty1 - ty0 + 1) * tile, h - y)
                if rw <= 0 or rh <= 0:
                    continue
                crop = cur.crop((x, y, x + rw, y + rh))
                b = io.BytesIO()
                crop.save(b, "WEBP", quality=q, method=2)
                data = b.getvalue()
                if len(data) > 160 * 1024:
                    return b"__FULL__"
                blobs.append((x, y, rw, rh, data))
            total = 6 + sum(12 + len(d) for *_rest, d in blobs)
            if not blobs or total > patch_max:
                return b"__FULL__"
            out = bytearray(b"PHU1")
            out += struct.pack(">H", len(blobs))
            for (x, y, rw, rh, data) in blobs:
                out += struct.pack(">HHHHI", x, y, rw, rh, len(data))
                out += data
            return bytes(out)
        except Exception:  # noqa: BLE001
            return b"__FULL__"

    def _bw_settings(self):
        """蓝牙档下当前生效的（质量, 宽度）。"""
        if not self._low_bw:
            return self.quality, self.base_width
        return self.bt_quality, self.bt_width

    # ------------------------------------------------------------------ 自适应抓屏宽度
    def _on_viewport(self, ws, msg):
        try:
            vw = float(msg.get("w", 0) or 0)
            vh = float(msg.get("h", 0) or 0)
            dpr = float(msg.get("dpr", 1) or 1)
            rot = int(msg.get("rot", 0) or 0) % 360
            fit = str(msg.get("fit", "contain") or "contain")
        except Exception:  # noqa: BLE001
            return
        if vw <= 0 or vh <= 0:
            return
        dpr = max(1.0, min(4.0, dpr))
        rot = rot if rot in (0, 90, 180, 270) else 0
        fit = fit if fit in ("contain", "cover") else "cover"
        key = "default" if ws is None else ws
        self._viewports[key] = (vw, vh, dpr, rot, fit)
        self._recalc_width()

    def _recalc_width(self):
        cap = self._capturer
        if not cap:
            return
        low = self._low_bw
        # 只有公网隧道客户端（没开蓝牙直连）时也走低带宽档的固定宽度，避免按手机物理分辨率放大到 1920px
        only_tunnel = (not low) and bool(self._tunnel_clients)
        with self._capture_lock:
            try:
                sw_, sh_ = cap.screen_size()
            except Exception:  # noqa: BLE001
                sw_, sh_ = 1920, 1080
            aspect = (sw_ / float(sh_)) if sh_ else (16.0 / 9.0)
            if low or only_tunnel:
                # 蓝牙/公网清晰档：固定清晰宽度（WebP 整帧体积可控），不再按手机物理分辨率放大到 1920px
                target = min(self.tun_width if only_tunnel else self.bt_width, max(sw_, 320))
            elif self.auto_width:
                need = 0.0
                for vw, vh, dpr, rot, fit in self._viewports.values():
                    wp, hp = vw * dpr, vh * dpr
                    if rot % 180 == 0:
                        n = max(wp, hp * aspect) if fit == "cover" else min(wp, hp * aspect)
                    else:
                        n = max(hp, wp * aspect) if fit == "cover" else min(hp, wp * aspect)
                    need = max(need, n)
                if need <= 0:
                    need = float(self.base_width)
                target = int(round(min(self.max_width_cap, max(480.0, need))))
            else:
                target = self.base_width
            target = max(320, min(target, max(sw_, 320), self.max_width_cap if not low else max(sw_, 320)))
            old = cap.max_width
            cap.set_max_width(target)
        if target != old:
            if low:
                self._emit(f"## 清晰档（低带宽）：画面宽度 {target}px / WebP 质量 {self.bt_quality} / {self.bt_fps} fps / 变化区域增量更新")
            elif only_tunnel:
                self._emit(f"## 公网隧道清晰档：画面宽度 {target}px / WebP 质量 {self.tun_quality} / 增量更新（按页面 ack 流控）")
            else:
                self._emit(f"## 已按手机屏幕分辨率调整画面宽度：{target}px")

    # ------------------------------------------------------------------ 输入
    def _handle_input(self, raw, ws=None):
        try:
            msg = json.loads(raw)
        except Exception:  # noqa: BLE001
            return
        t = msg.get("type")
        if t == "cast_req":
            # 「电视投屏」iframe 的 POST 等带请求体操作：经同一条 WS 转发给本机 CastServer
            if ws is not None:
                try:
                    loop = self._loop or asyncio.get_event_loop()
                    loop.create_task(self._cast_rpc(ws, msg))
                except Exception:  # noqa: BLE001
                    pass
            return
        if t == "viewport":
            self._on_viewport(ws, msg)
            return
        if t == "ack":
            # 页面画完一帧后回 ack（公网隧道用 ack 窗口流控，避免隧道缓冲积压旧帧）；
            # n = 本次确认的包数（整帧到来时页面会丢弃排队补丁并一次 ack 多个）
            if ws is not None:
                try:
                    n_ack = max(1, min(8, int(msg.get("n", 1) or 1)))
                    for _ in range(n_ack):
                        self._tun_on_ack(ws)
                except Exception:  # noqa: BLE001
                    pass
                self.wake_frame()
            return
        inj = self._injector
        try:
            if t == "move":
                inj.move(int(msg.get("x", 0)), int(msg.get("y", 0)))
            elif t == "click":
                inj.click(int(msg.get("x", 0)), int(msg.get("y", 0)), msg.get("button", "left"))
            elif t == "dblclick":
                inj.double_click(int(msg.get("x", 0)), int(msg.get("y", 0)), msg.get("button", "left"))
            elif t == "mousedown":
                inj.mouse_down(int(msg.get("x", 0)), int(msg.get("y", 0)), msg.get("button", "left"))
            elif t == "mouseup":
                inj.mouse_up(int(msg.get("x", 0)), int(msg.get("y", 0)), msg.get("button", "left"))
            elif t == "wheel":
                inj.wheel(int(msg.get("delta", 0)))
            elif t == "text":
                inj.type_text(str(msg.get("text", "")))
            elif t == "key":
                inj.press_key(str(msg.get("key", "")))
        except Exception:  # noqa: BLE001
            pass
        # 任何操作都立刻刷新一帧画面（不必等下一个刷新周期 / 字节预算），操作后马上能看到结果
        if self._low_bw or (ws is not None and ws in self._tunnel_clients):
            try:
                if ws is not None:
                    self._burst.add(ws)
            except Exception:  # noqa: BLE001
                pass
            self.wake_frame()


def local_ips() -> list[str]:
    """返回本机局域网 IPv4 列表（首选真实网卡地址）。"""
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ips.append(s.getsockname()[0])
        finally:
            s.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:  # noqa: BLE001
        pass
    if not ips:
        ips.append("127.0.0.1")
    return ips
