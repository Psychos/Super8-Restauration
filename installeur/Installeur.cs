// « Restauration Super 8.exe » : au premier lancement, installe Python, les bibliothèques et ffmpeg
// depuis leurs sites officiels dans %LOCALAPPDATA%\RestaurationSuper8, puis ouvre le logiciel.
// Compilation : construire.ps1 (compilateur C# livré avec Windows).
using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Text;

class Installeur
{
    const string VERSION = "1.1";
    const string UV = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip";
    const string FFMPEG = "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip";
    const string FFMPEG_SHA256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd";

    static string Racine, App, Env;

    [STAThread]
    static int Main()
    {
        Console.OutputEncoding = Encoding.UTF8;
        Console.Title = "Restauration Super 8 - installation";
        Racine = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "RestaurationSuper8");
        App = Path.Combine(Racine, "app");
        Env = Path.Combine(Racine, "env");
        string marque = Path.Combine(Racine, "pret-" + VERSION + ".txt");
        try
        {
            if (File.Exists(marque)) { Lancer(); return 0; }

            Console.WriteLine("Restauration Super 8 " + VERSION + " (logiciel gratuit)");
            Console.WriteLine();
            Console.WriteLine("Premier lancement : les composants vont être téléchargés depuis leurs sites officiels.");
            Console.WriteLine("Environ 300 Mo à télécharger, 1 Go sur le disque.");
            Console.WriteLine("Dossier : " + Racine);
            Console.WriteLine();
            Console.Write("Continuer ? (O/N) ");
            string r = (Console.ReadLine() ?? "").Trim().ToLowerInvariant();
            if (r != "o" && r != "oui") return 0;

            var d = new DriveInfo(Path.GetPathRoot(Racine));
            double besoin = 2e9;
            if (d.AvailableFreeSpace < besoin)
                throw new Exception("Il faut environ " + besoin / 1e9 + " Go libres sur le disque " + d.Name);

            Directory.CreateDirectory(Racine);
            ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072; // TLS 1.2
            CopierApp();

            Etape("1/4  Outil d'installation");
            string dossierUv = Path.Combine(Racine, "uv");
            string uv = Path.Combine(dossierUv, "uv.exe");
            if (!File.Exists(uv)) Extraire(UV, dossierUv, "uv.exe", null);

            Etape("2/4  Python");
            string python = Path.Combine(Env, @"Scripts\python.exe");
            if (!File.Exists(python)) Executer(uv, "venv --python 3.11 --python-preference only-managed \"" + Env + "\"");

            Etape("3/4  Bibliothèques");
            string cible = "pip install --python \"" + python + "\" ";
            Executer(uv, cible + "-r \"" + Path.Combine(App, "requirements.txt") + "\"");

            Etape("4/4  ffmpeg (lecture et écriture des vidéos)");
            string ff = Path.Combine(Racine, "ffmpeg");
            if (!File.Exists(Path.Combine(ff, "ffmpeg.exe"))) Extraire(FFMPEG, ff, "ffmpeg.exe", FFMPEG_SHA256);

            Raccourci();
            File.WriteAllText(marque, DateTime.Now.ToString("s"));
            Console.WriteLine();
            Console.WriteLine("Installation terminée. Un raccourci « Restauration Super 8 » est sur le Bureau.");
            Lancer();
            return 0;
        }
        catch (Exception e)
        {
            Console.WriteLine();
            Console.WriteLine("ERREUR : " + e.Message);
            Console.WriteLine("Vérifie la connexion Internet puis relance : ce qui est déjà téléchargé est gardé.");
            Console.WriteLine("Appuie sur Entrée pour fermer.");
            Console.ReadLine();
            return 1;
        }
    }

    static void Etape(string t) { Console.WriteLine(); Console.WriteLine("=== " + t); }

    static void CopierApp()
    {
        using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("app.zip"))
        using (var z = new ZipArchive(s))
            foreach (ZipArchiveEntry e in z.Entries)
            {
                if (e.Name.Length == 0) continue;
                string f = Path.Combine(App, e.FullName.Replace('/', '\\'));
                Directory.CreateDirectory(Path.GetDirectoryName(f));
                e.ExtractToFile(f, true);
            }
    }

    // Télécharge une archive zip (empreinte contrôlée si elle est connue) et en sort le fichier « utile »
    static void Extraire(string url, string dossier, string utile, string sha256)
    {
        string tmp = Path.Combine(Racine, "telechargement.zip");
        Console.WriteLine(url);
        var q = (HttpWebRequest)WebRequest.Create(url);
        q.UserAgent = "RestaurationSuper8";
        q.ReadWriteTimeout = 60000;
        using (WebResponse rep = q.GetResponse())
        using (Stream src = rep.GetResponseStream())
        using (FileStream dst = File.Create(tmp))
        {
            long total = rep.ContentLength, fait = 0;
            var bloc = new byte[1 << 17];
            int n; int dernier = -1;
            while ((n = src.Read(bloc, 0, bloc.Length)) > 0)
            {
                dst.Write(bloc, 0, n);
                fait += n;
                int pc = total > 0 ? (int)(fait * 100 / total) : 0;
                if (pc != dernier) { dernier = pc; Console.Write("\r   " + pc + " %  (" + fait / 1000000 + " Mo)   "); }
            }
            Console.WriteLine();
            if (total > 0 && fait != total) throw new Exception("Téléchargement incomplet.");
        }
        if (sha256 != null)
            using (var h = System.Security.Cryptography.SHA256.Create())
            using (FileStream f = File.OpenRead(tmp))
                if (BitConverter.ToString(h.ComputeHash(f)).Replace("-", "").ToLowerInvariant() != sha256)
                    throw new Exception("Le fichier téléchargé n'est pas celui attendu.");
        Directory.CreateDirectory(dossier);
        using (ZipArchive z = ZipFile.OpenRead(tmp))
            foreach (ZipArchiveEntry e in z.Entries)
                if (e.Name == utile) e.ExtractToFile(Path.Combine(dossier, e.Name), true);
        File.Delete(tmp);
        if (!File.Exists(Path.Combine(dossier, utile))) throw new Exception(utile + " absent de l'archive.");
    }

    static void Executer(string exe, string args)
    {
        var i = new ProcessStartInfo(exe, args) { UseShellExecute = false };
        i.EnvironmentVariables["UV_PYTHON_INSTALL_DIR"] = Path.Combine(Racine, "python");
        i.EnvironmentVariables["UV_CACHE_DIR"] = Path.Combine(Racine, "cache");
        i.EnvironmentVariables["UV_HTTP_TIMEOUT"] = "600";
        using (Process p = Process.Start(i))
        {
            p.WaitForExit();
            if (p.ExitCode != 0) throw new Exception("Une étape de l'installation a échoué.");
        }
    }

    static void Lancer()
    {
        var i = new ProcessStartInfo(Path.Combine(Env, @"Scripts\pythonw.exe"), "\"" + Path.Combine(App, "interface.py") + "\"")
        { UseShellExecute = false, WorkingDirectory = App };
        Process.Start(i);
    }

    static void Raccourci()
    {
        try
        {
            string cible = Path.Combine(Racine, "Restauration Super 8.exe");
            string moi = Assembly.GetExecutingAssembly().Location;
            if (!String.Equals(moi, cible, StringComparison.OrdinalIgnoreCase)) File.Copy(moi, cible, true);
            Type t = Type.GetTypeFromProgID("WScript.Shell");
            object sh = Activator.CreateInstance(t);
            string lnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "Restauration Super 8.lnk");
            object l = t.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, sh, new object[] { lnk });
            l.GetType().InvokeMember("TargetPath", BindingFlags.SetProperty, null, l, new object[] { cible });
            l.GetType().InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, l, new object[] { Racine });
            l.GetType().InvokeMember("Save", BindingFlags.InvokeMethod, null, l, null);
        }
        catch (Exception e) { Console.WriteLine("(Raccourci non créé : " + e.Message + ")"); }
    }
}
