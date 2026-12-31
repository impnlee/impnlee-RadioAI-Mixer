; Inno Setup script for impnlee RadioAI Mixer.
; Build with: & "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" installer.iss
; Default install folder: root of the system drive, for example C:\impnlee RadioAI Mixer

#define AppName "impnlee RadioAI Mixer"
#define AppVersion "0.3.21"
#define AppPublisher "impnlee"
#define AppExe "impnlee RadioAI Mixer.exe"

[Setup]
AppId={{8E7C6F0B-3B43-4A0F-9A2E-6D6A9E71C5B2}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL=https://impnlee.com
DefaultDirName={sd}\impnlee RadioAI Mixer
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir=dist
OutputBaseFilename=impnlee-RadioAI-Mixer-Setup-{#AppVersion}
SetupIconFile=assets\impnlee.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "ffmpeg\bin\ffmpeg.exe"; DestDir: "{app}\ffmpeg\bin"; Flags: ignoreversion
Source: "data\tts\*"; DestDir: "{app}\data\tts"; Flags: ignoreversion recursesubdirs createallsubdirs onlyifdoesntexist
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "Start {#AppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\data"
Type: dirifempty; Name: "{app}\ffmpeg\bin"
Type: dirifempty; Name: "{app}\ffmpeg"
Type: dirifempty; Name: "{app}"
