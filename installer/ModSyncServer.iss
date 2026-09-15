; ModSync Server. AppId, папка и имя exe совпадают с 2.0.x — автозапуск в реестре продолжает работать.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef DistDir
  #define DistDir "work\dist\ModSyncServer"
#endif

[Setup]
AppId=ModSync Server
AppName=ModSync Server
AppVersion={#AppVersion}
AppVerName=ModSync Server {#AppVersion}
AppPublisher=SkyLett / bar7dtd.ru
AppPublisherURL=http://bar7dtd.ru
AppSupportURL=https://github.com/Leo111444/ModSync
DefaultDirName={autopf}\ModSyncServer
DefaultGroupName=ModSync Server
UninstallDisplayIcon={app}\ModSyncServer.exe
OutputBaseFilename=ModSyncServer_Setup_v{#AppVersion}
SetupIconFile=..\server_web\favicon.ico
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
russian.RunApp=Запустить ModSync Server
english.RunApp=Launch ModSync Server

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:Extra}"; Flags: unchecked

[InstallDelete]
; остатки версии 2.0.x на PyQt6
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\favicon.ico"

[Files]
Source: "{#DistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\ModSync Server"; Filename: "{app}\ModSyncServer.exe"
Name: "{autodesktop}\ModSync Server"; Filename: "{app}\ModSyncServer.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ModSyncServer.exe"; Description: "{cm:RunApp}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; данные сервера в %ProgramData%\ModSyncServer не удаляются
