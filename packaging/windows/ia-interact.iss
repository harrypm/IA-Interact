; Inno Setup script for the IA Interact Windows installer.
;
; Build (from the repo root, after PyInstaller made dist\ia-interact.exe):
;   iscc /DAppVersion=1.3.1 /DArch=x86_64 packaging\windows\ia-interact.iss
; Output: release\ia-interact-windows-<Arch>-setup.exe
;
; Installs per-user by default (no admin prompt); the installer offers
; "all users" when started elevated. Settings live in the user's profile
; (~/.config/ia-interact) and are left alone on uninstall.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef Arch
  #define Arch "x86_64"
#endif

[Setup]
AppId={{6E1B6C0E-6C0B-4C5E-9E53-1A1F1A7E1D31}
AppName=IA Interact
AppVersion={#AppVersion}
AppVerName=IA Interact {#AppVersion}
AppPublisher=Harry Munday
AppPublisherURL=https://github.com/harrypm/IA-Interact
AppSupportURL=https://github.com/harrypm/IA-Interact/issues
AppUpdatesURL=https://github.com/harrypm/IA-Interact/releases
VersionInfoVersion={#AppVersion}
DefaultDirName={autopf}\IA Interact
DefaultGroupName=IA Interact
DisableProgramGroupPage=yes
LicenseFile=..\..\LICENSE
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog commandline
OutputDir=..\..\release
OutputBaseFilename=ia-interact-windows-{#Arch}-setup
SetupIconFile=..\..\assets\icons\internet-archive.ico
UninstallDisplayIcon={app}\ia-interact.exe
UninstallDisplayName=IA Interact
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
#if Arch == "arm64"
ArchitecturesAllowed=arm64
ArchitecturesInstallIn64BitMode=arm64
#else
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\..\dist\ia-interact.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion
Source: "..\..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\IA Interact"; Filename: "{app}\ia-interact.exe"
Name: "{group}\Uninstall IA Interact"; Filename: "{uninstallexe}"
Name: "{autodesktop}\IA Interact"; Filename: "{app}\ia-interact.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ia-interact.exe"; Description: "{cm:LaunchProgram,IA Interact}"; Flags: nowait postinstall skipifsilent
