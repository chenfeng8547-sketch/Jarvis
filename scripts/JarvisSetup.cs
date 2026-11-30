using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Windows.Forms;
using Microsoft.Win32;

static class JarvisSetup
{
    const string RegistryEntry = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\JarvisPublicDesktop";
    const string Publisher = "Jarvis";
    static readonly string Local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
    static readonly string ApplicationDir = Path.Combine(Local, "Programs", "JarvisPublic");
    static readonly string ApplicationExe = Path.Combine(ApplicationDir, "Jarvis.exe");

    [STAThread]
    static int Main(string[] args)
    {
        bool quiet = args.Contains("--quiet") || args.Contains("--verify-package");
        try
        {
            object build = Registry.GetValue(@"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows NT\CurrentVersion",
                "CurrentBuildNumber", "0");
            int buildNumber;
            if (!Environment.Is64BitOperatingSystem || !Int32.TryParse(Convert.ToString(build), out buildNumber) ||
                buildNumber < 22000)
                throw new InvalidOperationException("需要 Windows 11 x64。");
#if !UNINSTALLER
            if (args.Length == 1 && args[0] == "--verify-package")
            {
                VerifyPackage();
                return 0;
            }
#endif
            if (Process.GetProcessesByName("Jarvis").Any(process => UsesInstalledExecutable(process)))
                throw new InvalidOperationException("请从系统托盘退出已安装的 Jarvis，再继续。");
#if UNINSTALLER
            if (args.Length == 2 && args[0] == "--finish-removal")
            {
                try { using (Process owner = Process.GetProcessById(Int32.Parse(args[1]))) owner.WaitForExit(10000); }
                catch (ArgumentException) { }
                RemoveProgramDirectory();
                return 0;
            }
            if (!quiet && MessageBox.Show("卸载 Jarvis？个人设置、声纹和人物档案会保留。", "卸载 Jarvis",
                MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
                return 0;
            bool purge = !quiet && MessageBox.Show("是否同时永久删除这台电脑上 Jarvis 的个人数据、样本和保存的 API 凭据？",
                "清除个人数据", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                MessageBoxDefaultButton.Button2) == DialogResult.Yes;
            Uninstall(purge);
#else
            DialogResult answer = quiet ? DialogResult.No : MessageBox.Show(
                "安装 Jarvis 并在登录 Windows 后自动打开？\n\n选择「否」可仅安装。",
                "安装 Jarvis", MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
            if (answer == DialogResult.Cancel) return 0;
            Install(quiet, answer == DialogResult.Yes || args.Contains("--login"));
#endif
            return 0;
        }
        catch (Exception error)
        {
            if (!quiet)
                MessageBox.Show(error.Message, "Jarvis", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    static bool UsesInstalledExecutable(Process process)
    {
        using (process)
        {
            try { return String.Equals(process.MainModule.FileName, ApplicationExe, StringComparison.OrdinalIgnoreCase); }
            catch (System.ComponentModel.Win32Exception) { return false; }
            catch (InvalidOperationException) { return false; }
        }
    }

#if !UNINSTALLER
    static void VerifyPackage()
    {
        string stage = Path.Combine(Path.GetTempPath(), "JarvisVerify-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(stage);
        try
        {
            ExtractPayload(stage);
            ProcessStartInfo info = new ProcessStartInfo(Path.Combine(stage, "Jarvis.exe"), "--check-install");
            info.UseShellExecute = false;
            info.EnvironmentVariables["LOCALAPPDATA"] = Path.Combine(stage, "verify-user");
            info.EnvironmentVariables["JARVIS_DATA_DIR"] = Path.Combine(stage, "verify-user", "Jarvis");
            info.EnvironmentVariables["QT_QPA_PLATFORM"] = "offscreen";
            using (Process check = Process.Start(info))
            {
                if (!check.WaitForExit(30000))
                {
                    check.Kill();
                    throw new IOException("桌面安装自检超时。");
                }
                if (check.ExitCode != 0) throw new IOException("桌面安装自检失败。");
            }
        }
        finally { Directory.Delete(stage, true); }
    }

    static void ExtractPayload(string destination)
    {
        using (Stream payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("Jarvis.Package"))
        using (ZipArchive archive = new ZipArchive(payload, ZipArchiveMode.Read))
            archive.ExtractToDirectory(destination);
    }

    static void Install(bool quiet, bool login)
    {
        string stage = ApplicationDir + ".setup-" + Guid.NewGuid().ToString("N");
        string backup = ApplicationDir + ".previous-" + Guid.NewGuid().ToString("N");
        Directory.CreateDirectory(stage);
        try
        {
            ExtractPayload(stage);
            if (!File.Exists(Path.Combine(stage, "Jarvis.exe")))
                throw new InvalidDataException("安装包缺少 Jarvis.exe。");
            if (Directory.Exists(ApplicationDir))
            {
                if (!File.Exists(Path.Combine(ApplicationDir, "JarvisUninstall.exe")))
                    throw new IOException("安装目录里有其他文件，请先核对该目录。");
                if ((File.GetAttributes(ApplicationDir) & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("安装目录已重定向，请先核对该目录。");
                Directory.Move(ApplicationDir, backup);
            }
            try { Directory.Move(stage, ApplicationDir); }
            catch
            {
                if (Directory.Exists(backup)) Directory.Move(backup, ApplicationDir);
                throw;
            }
            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(RegistryEntry))
            {
                key.SetValue("DisplayName", "Jarvis");
                key.SetValue("DisplayVersion", "3.0.0");
                key.SetValue("Publisher", Publisher);
                key.SetValue("InstallLocation", ApplicationDir);
                key.SetValue("DisplayIcon", ApplicationExe);
                key.SetValue("UninstallString", Quote(Path.Combine(ApplicationDir, "JarvisUninstall.exe")));
                key.SetValue("NoModify", 1);
                key.SetValue("NoRepair", 1);
            }
            if (!quiet)
            {
                Link(Environment.SpecialFolder.DesktopDirectory);
                Link(Environment.SpecialFolder.Programs);
                if (login) Link(Environment.SpecialFolder.Startup, "--tray");
                else DeleteLink(Environment.SpecialFolder.Startup);
            }
            if (Directory.Exists(backup)) Directory.Delete(backup, true);
            if (!quiet) Process.Start(ApplicationExe);
        }
        finally
        {
            if (Directory.Exists(stage)) Directory.Delete(stage, true);
        }
    }

    static void Link(Environment.SpecialFolder folder, string arguments = "")
    {
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        dynamic link = shell.CreateShortcut(ShortcutPath(folder));
        link.TargetPath = ApplicationExe;
        link.Arguments = arguments;
        link.WorkingDirectory = ApplicationDir;
        link.Save();
    }
#else
    static void Uninstall(bool purge)
    {
        if (purge)
        {
            using (Process cleanup = Process.Start(ApplicationExe, "--purge-personal-data"))
            {
                cleanup.WaitForExit();
                if (cleanup.ExitCode != 0) throw new IOException("个人数据清除失败。");
            }
        }
        DeleteLink(Environment.SpecialFolder.DesktopDirectory);
        DeleteLink(Environment.SpecialFolder.Programs);
        DeleteLink(Environment.SpecialFolder.Startup);
        Registry.CurrentUser.DeleteSubKeyTree(RegistryEntry, false);
        if (Directory.Exists(ApplicationDir))
        {
            string temporary = Path.Combine(Path.GetTempPath(), "JarvisUninstall-" + Guid.NewGuid().ToString("N") + ".exe");
            File.Copy(Assembly.GetExecutingAssembly().Location, temporary);
            Process.Start(temporary, "--finish-removal " + Process.GetCurrentProcess().Id);
        }
    }

    static void RemoveProgramDirectory()
    {
        if (!File.Exists(Path.Combine(ApplicationDir, "JarvisUninstall.exe")))
            return;
        if ((File.GetAttributes(ApplicationDir) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("安装目录已重定向，无法卸载。");
        Directory.Delete(ApplicationDir, true);
    }
#endif

    static string Quote(string value) { return "\"" + value + "\""; }
    static string ShortcutPath(Environment.SpecialFolder folder)
    {
        return Path.Combine(Environment.GetFolderPath(folder), "Jarvis 参评版.lnk");
    }
    static void DeleteLink(Environment.SpecialFolder folder)
    {
        string path = ShortcutPath(folder);
        if (!File.Exists(path)) return;
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        dynamic link = shell.CreateShortcut(path);
        if (String.Equals((string)link.TargetPath, ApplicationExe, StringComparison.OrdinalIgnoreCase))
            File.Delete(path);
    }
}
