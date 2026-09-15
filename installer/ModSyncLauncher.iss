; ModSync Launcher. AppId и папка остались от ModSync Client — установка поверх 2.0.x обновляет её.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef DistDir
  #define DistDir "work\dist\ModSyncLauncher"
#endif

[Setup]
AppId=ModSync Client
AppName=ModSync Launcher
AppVersion={#AppVersion}
AppVerName=ModSync Launcher {#AppVersion}
AppPublisher=SkyLett / bar7dtd.ru
AppPublisherURL=http://bar7dtd.ru
AppSupportURL=https://github.com/Leo111444/ModSync
DefaultDirName={autopf}\ModSyncClient
DefaultGroupName=ModSync Launcher
UninstallDisplayName=ModSync Launcher
UninstallDisplayIcon={app}\ModSyncLauncher.exe
OutputBaseFilename=ModSyncLauncher_Setup_v{#AppVersion}
SetupIconFile=..\client_web\favicon.ico
Compression=lzma2/ultra64
SolidCompression=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
MinVersion=10.0
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
russian.Extra=Дополнительно:
english.Extra=Additional:
russian.DesktopIcon=Создать ярлык на рабочем столе
english.DesktopIcon=Create a desktop shortcut
russian.Startup=Запускать при старте Windows
english.Startup=Start with Windows
russian.RunApp=Запустить ModSync Launcher
english.RunApp=Launch ModSync Launcher

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:Extra}"
Name: "startup"; Description: "{cm:Startup}"; GroupDescription: "{cm:Extra}"; Flags: unchecked

[InstallDelete]
; остатки версии 2.0.x на PyQt6
Type: files; Name: "{app}\ModSyncClient.exe"
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\favicon.ico"
Type: files; Name: "{autodesktop}\ModSync Client.lnk"
Type: files; Name: "{userstartup}\ModSync Client.lnk"
Type: filesandordirs; Name: "{group}\..\ModSync Client"

[Files]
Source: "{#DistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\ModSync Launcher"; Filename: "{app}\ModSyncLauncher.exe"
Name: "{autodesktop}\ModSync Launcher"; Filename: "{app}\ModSyncLauncher.exe"; Tasks: desktopicon
Name: "{userstartup}\ModSync Launcher"; Filename: "{app}\ModSyncLauncher.exe"; Tasks: startup

[Run]
Filename: "{app}\ModSyncLauncher.exe"; Description: "{cm:RunApp}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; настройки игрока в %APPDATA%\ModSyncClient не удаляются
