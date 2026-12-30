; Anwin Fall — Windows 11 One-Click Installer (Inno Setup 6)
; Builds a self-contained per-user installer so common users do not need
; Git, Python, Rust, or Visual Studio Build Tools.
;
; Usage:
;   iscc /DAppVersion=0.3.0 /DPayloadDir=..\..\dist\installer_payload packaging\windows\AnwinFall.iss

#ifndef AppVersion
  #define AppVersion "0.3.0"
#endif

#ifndef PayloadDir
  #define PayloadDir "..\..\dist\installer_payload"
#endif

[Setup]
AppId={{9F2C6E4B-3D8A-4B1C-9E72-A4F6B1C8D205}
AppName=Anwin Fall
AppVersion={#AppVersion}
AppVerName=Anwin Fall {#AppVersion}
AppPublisher=Anwin Fall
AppPublisherURL=https://github.com/stark-industries-anwin/anwin-fall
AppSupportURL=https://github.com/stark-industries-anwin/anwin-fall/issues
AppUpdatesURL=https://github.com/stark-industries-anwin/anwin-fall/releases
DefaultDirName={localappdata}\Programs\Anwin Fall
DefaultGroupName=Anwin Fall
DisableProgramGroupPage=yes
LicenseFile=..\..\LICENSE
OutputDir=..\..\dist
OutputBaseFilename=AnwinFall-Setup-x64
SetupIconFile=..\..\assets\anwin-fall.ico
UninstallDisplayIcon={app}\assets\anwin-fall.ico
UninstallDisplayName=Anwin Fall
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
ChangesAssociations=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional icons:"; Flags: checkedonce

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Anwin Fall"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m freefall.windows_gui"; WorkingDir: "{app}"; IconFilename: "{app}\assets\anwin-fall.ico"; Comment: "Launch Anwin Fall Voice & Screen Assistant"
Name: "{autoprograms}\Anwin Fall (Admin)"; Filename: "{app}\Launch Anwin Fall GUI (Admin).cmd"; WorkingDir: "{app}"; IconFilename: "{app}\assets\anwin-fall.ico"; Comment: "Launch Anwin Fall with Administrator access"
Name: "{autodesktop}\Anwin Fall"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m freefall.windows_gui"; WorkingDir: "{app}"; IconFilename: "{app}\assets\anwin-fall.ico"; Tasks: desktopicon; Comment: "Launch Anwin Fall Voice & Screen Assistant"

[Run]
Filename: "{app}\python\pythonw.exe"; Parameters: "-m freefall.windows_gui"; WorkingDir: "{app}"; Description: "Launch Anwin Fall now"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Clean up Python bytecode and staged updates created under {app} (user settings & DPAPI key in %LOCALAPPDATA%\Freefall are kept intact).
Type: filesandordirs; Name: "{app}\src\freefall\__pycache__"
Type: filesandordirs; Name: "{app}\python\Lib\site-packages\__pycache__"
