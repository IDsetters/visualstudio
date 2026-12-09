#!/usr/bin/env python3
import os
os.chdir(r'e:\IDstudio\OpenMontage')

template = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IDstudio — Creative Intelligence</title>
<link rel="stylesheet" href="/static/style.css">
</head>
<body>
<div class="app">
  <header class="topbar">
    <button class="mobile-menu-btn" id="menuBtn" aria-label="Abrir menu">☰</button>
    <div class="topbar-brand">
      <span class="dot"></span>
      <span>IDstudio</span>
      <span class="topbar-sub">CREATIVE ENGINE • LOCAL</span>
    </div>
    <nav class="topbar-nav" id="topNav">
      <button class="active" onclick="tab('t0',this)">00. Conexões &amp; Auth</button>
      <button onclick="tab('t1',this)">01. Curadoria &amp; Locus</button>
      <button onclick="tab('t2',this)">02. Clonagem em Lote</button>
      <button onclick="tab('t3',this)">03. Explorador de Locus</button>
      <button onclick="tab('t4',this)">04. Estúdio de Vídeo</button>
    </nav>
  </header>

  <div class="sidebar-overlay" id="sidebarOverlay" onclick="closeSidebar()"></div>
  <aside class="sidebar" id="sidebar">
    <nav>
      <button class="sidebar-btn active" onclick="tab('t0',this); closeSidebar()">00. Conexões &amp; Auth</button>
      <button class="sidebar-btn" onclick="tab('t1',this); closeSidebar()">01. Curadoria &amp; Locus</button>
      <button class="sidebar-btn" onclick="tab('t2',this); closeSidebar()">02. Clonagem em Lote</button>
      <button class="sidebar-btn" onclick="tab('t3',this); closeSidebar()">03. Explorador de Locus</button>
      <button class="sidebar-btn" onclick="tab('t4',this); closeSidebar()">04. Estúdio de Vídeo</button>
    </nav>
    <div class="sidebar-footer">
      <div class="sidebar-status"><span class="dot on"></span><span>LLM Local: 8082</span></div>
      <div class="sidebar-status"><span class="dot on"></span><span>FFmpeg: ./bin</span></div>
    </div>
  </aside>

  <main class="main" id="mainContent">

    <div id="t0" class="panel active">
      <h1>00 / Conexões &amp; Autenticação</h1>
      <div class="card">
        <div id="authStatusBox" class="box" style="margin:0;">Verificando conexões locais...</div>
        <div class="row">
          <button class="btn-start" onclick="loginService('midjourney')">🔑 Conectar Midjourney</button>
          <button class="btn-start" onclick="loginService('kittl')">🔑 Conectar Kittl</button>
        </div>
        <div class="row">
          <button class="btn-start" onclick="loginService('canva')">🔑 Conectar Canva</button>
          <button class="btn-secondary" onclick="checkAuth()">↻ Atualizar Status</button>
        </div>
        <label class="check-row"><input id="usarPerfilPrincipal" type="checkbox"> Usar meu perfil principal do Chrome (contas já logadas no dia a dia, em vez do perfil isolado de automação)</label>
        <div class="hint">Perfil isolado (padrão): cada serviço abre o Chrome com um perfil próprio em <code>browser_profiles/</code> — nunca apagamos cookies, <code>Default/Preferences</code> ou <code>Local State</code> entre reinícios, só locks travados (<code>SingletonLock</code>/<code>SingletonSocket</code>/<code>SingletonCookie</code>). Perfil principal: abre com o seu Chrome de todo dia, já logado.</div>
      </div>
    </div>
"""