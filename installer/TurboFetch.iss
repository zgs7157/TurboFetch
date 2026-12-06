; TurboFetch 安装包脚本（Inno Setup 6）
#define MyAppName "极速下载器"
#define MyAppNameEn "TurboFetch"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "zgs7157"
#define MyAppExe "TurboFetch.exe"

[Setup]
AppId={{5EC5BBB1-3047-47D8-BE61-4EC9F834FBDB}
AppName={#MyAppName} {#MyAppNameEn}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppNameEn}
DefaultGroupName={#MyAppName} {#MyAppNameEn}
DisableProgramGroupPage=yes
OutputDir=output
OutputBaseFilename=TurboFetch_Setup_v{#MyAppVersion}
SetupIconFile=assets\app.ico
UninstallDisplayIcon={app}\{#MyAppExe}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
LicenseFile=assets\LICENSE

[Languages]
Name: "chs"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "在桌面创建快捷方式"; GroupDescription: "附加图标:"; Flags: checkedonce

[Files]
Source: "assets\{#MyAppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "assets\app.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "assets\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "assets\使用说明.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName} {#MyAppNameEn}"; Filename: "{app}\{#MyAppExe}"
Name: "{group}\卸载 {#MyAppNameEn}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName} {#MyAppNameEn}"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExe}"; Description: "安装完成后立即运行 {#MyAppNameEn}"; Flags: nowait postinstall skipifsilent
