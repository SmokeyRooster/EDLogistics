# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['EDLogistics_WebView2.pyw'],
    pathex=[],
    binaries=[],
    datas=[
        ('data/colonization_costs2.json', 'data'),
        ('freesound_community-correct-38597.mp3', '.'),
        ('freesound_community-a320-tritone-chime-104562.mp3', '.'),
        ('freesound_community-subway-station-chime-100558.mp3', '.'),
    ],
    hiddenimports=['webview', 'webview.platforms.winforms', 'webview.platforms.edgechromium', 'clr', 'pythonnet', 'clr_loader', 'galtea_dispatch', 'ravencolonial_sync', 'station_market_intel', 'community_sync', 'navigation_manager', 'carrier_planner', 'group_op_sync', 'heartbeat_sync', 'updater', 'enhanced_ingest', 'plugin_manager', 'gdr_places', 'gdr_market', 'route_planner', 'fleet_finance', 'game_watch', 'carrier_route'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'unittest', 'pydoc', 'test', 'xmlrpc', 'pdb', 'doctest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='EDLogistics',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['CarrierDashboard.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='EDLogistics',
)
