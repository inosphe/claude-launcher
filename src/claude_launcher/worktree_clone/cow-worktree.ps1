#Requires -Version 5.1
<#
.SYNOPSIS
    ReFS block-clone engine of claunch's worktree_clone.clone(). Not run by hand.
.DESCRIPTION
    claude_launcher.worktree_clone (called by claunch's worktree creation)
    decides everything: the request, the spec, the clone method, links and
    post steps; git setup is its caller's. It runs this script only for the
    cow and full_copy methods, to copy a working tree with ReFS block cloning
    (FSCTL_DUPLICATE_EXTENTS_TO_FILE; a file that cannot be cloned is copied).

    Input:  -Engine -RequestFile <path>, a UTF-8 JSON file
            {"source": "<dir>", "destination": "<dir>", "exclude": ["<pattern>", ...],
             "parallelism": 16, "cache_dir": "<dir>"}
            Exclude patterns: exact name (any depth), "prefix*", "a/b" path.
            A top-level ".git" (directory, or the file of a linked worktree)
            is never copied.
    Output: progress and a per-folder report on stderr; one JSON line on
            stdout, last: {"total", "cow", "fallback", "errors", "error",
            "junctions": {"<rel>": "<target>"}, "file_links": {"<rel>": <tag>},
            "skipped": ["<rel>", ...], "cache_hit": true|false}.
            Junctions met in the source are listed, not followed or made:
            the caller re-creates them. File reparse points (a file symlink,
            a deduplicated file, a cloud placeholder, ...) are listed with
            their reparse tag (read from the directory entry, 0 if unread)
            and never opened or copied: the caller re-creates a symlink
            and reports the rest.
    Exit:   0 the copy ran (per-file errors are counted in "errors"),
            2 bad request or enumeration error ("error" says which).
    Cache:  the C# engine is compiled once to
            <cache_dir>\cow-engine-<key>.dll (claunch: <launcher home>\cache\clone-engine),
            key = sha256(C# source + PS edition/version + .NET version), and
            loaded from there while the key matches ("cache_hit": true).
            Without -Engine the script refuses (exit 2).
#>
# Not an advanced script: unknown arguments (the old -Name/-NewBranch/...
# usage) land in $args and get the refusal below instead of a binding error.
param(
    [switch]$Engine,
    [string]$RequestFile
)

if (-not $Engine) {
    [Console]::Error.WriteLine("cow-worktree.ps1 is the block-clone engine of claunch's worktree_clone module and is not run by hand.")
    [Console]::Error.WriteLine("Make a worktree with claunch (its worktree creation calls this engine with -Engine -RequestFile).")
    exit 2
}

$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8

function Out-Result($Result, [int]$Code) {
    [Console]::Out.WriteLine(($Result | ConvertTo-Json -Compress -Depth 4))
    exit $Code
}

function Out-Failure([string]$Message) {
    Out-Result ([ordered]@{ total = 0; cow = 0; fallback = 0; errors = 0; error = $Message;
                            junctions = @{}; file_links = @{}; skipped = @(); cache_hit = $false }) 2
}

try {
    $req = [System.IO.File]::ReadAllText($RequestFile, $utf8) | ConvertFrom-Json
} catch {
    Out-Failure "cannot read the request file '$RequestFile': $($_.Exception.Message)"
}
if (-not $req.source -or -not (Test-Path -LiteralPath $req.source -PathType Container)) {
    Out-Failure "source is not a directory: '$($req.source)'"
}
if (-not $req.destination) { Out-Failure "no destination in the request" }
$parallelism = if ($req.parallelism) { [int]$req.parallelism } else { 16 }
$exclude = [string[]]@($req.exclude | Where-Object { $_ })
if (-not $req.cache_dir) { Out-Failure "no cache_dir in the request" }
$cacheDir = [string]$req.cache_dir

# ============================================================
# ReFS Block Cloning via P/Invoke
# ============================================================
# Compiled once into a DLL and reused while nothing changed (Add-Type of
# this source costs seconds and memory on every run; unreal-setup-5j5).
$EngineSource = @"
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;

public class CloneResult
{
    public int Total;
    public int CowSuccess;
    public int Fallback;
    public int Errors;
    public string ErrorMessage;
    // Junctions found: relative path -> absolute target
    public Dictionary<string, string> Junctions = new Dictionary<string, string>();
    // Directories skipped by exclude rules (only first-level matches)
    public List<string> Skipped = new List<string>();
    // File reparse points found: relative path -> reparse tag (0 if unread).
    // Never opened or copied: the caller re-creates a symlink and reports
    // every other tag (claunch-83xc9).
    public Dictionary<string, uint> FileLinks = new Dictionary<string, uint>();
    // Per-folder stats (up to 3 depth): folder -> (cow, fallback) counts
    public ConcurrentDictionary<string, int[]> FolderStats = new ConcurrentDictionary<string, int[]>();
}

public static class RefsBlockClone
{
    const uint FSCTL_DUPLICATE_EXTENTS_TO_FILE = 0x00098344u;
    const uint FSCTL_GET_INTEGRITY_INFORMATION = 0x0009027Cu;

    [StructLayout(LayoutKind.Sequential)]
    struct DUPLICATE_EXTENTS_DATA
    {
        public IntPtr FileHandle;
        public long SourceFileOffset;
        public long TargetFileOffset;
        public long ByteCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct INTEGRITY_INFO
    {
        public ushort ChecksumAlgorithm;
        public ushort Reserved;
        public uint Flags;
        public uint ChecksumChunkSizeInBytes;
        public uint ClusterSizeInBytes;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool DeviceIoControl(
        IntPtr hDevice, uint code,
        ref DUPLICATE_EXTENTS_DATA inBuf, int inSize,
        IntPtr outBuf, int outSize,
        out int returned, IntPtr overlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool DeviceIoControl(
        IntPtr hDevice, uint code,
        IntPtr inBuf, int inSize,
        out INTEGRITY_INFO outBuf, int outSize,
        out int returned, IntPtr overlapped);

    // GetFinalPathNameByHandle: resolve junction/symlink targets (.NET Framework compatible)
    const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000u;
    const uint FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000u;
    const uint OPEN_EXISTING = 3;
    const uint VOLUME_NAME_DOS = 0x0;

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr CreateFile(
        string lpFileName, uint dwDesiredAccess, uint dwShareMode,
        IntPtr lpSecurityAttributes, uint dwCreationDisposition,
        uint dwFlagsAndAttributes, IntPtr hTemplateFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr hObject);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern uint GetFinalPathNameByHandle(
        IntPtr hFile, System.Text.StringBuilder lpszFilePath,
        uint cchFilePath, uint dwFlags);

    public static string ResolveJunctionTarget(string path)
    {
        // Open the junction itself (not following it) to get the real target
        IntPtr h = CreateFile(path, 0, 0x7 /* READ|WRITE|DELETE share */,
            IntPtr.Zero, OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS, IntPtr.Zero);
        if (h == IntPtr.Zero || h == new IntPtr(-1)) return null;
        try
        {
            var sb = new System.Text.StringBuilder(1024);
            uint len = GetFinalPathNameByHandle(h, sb, (uint)sb.Capacity, VOLUME_NAME_DOS);
            if (len == 0) return null;
            string result = sb.ToString();
            // Strip \\?\ prefix
            if (result.StartsWith(@"\\?\")) result = result.Substring(4);
            return result;
        }
        finally { CloseHandle(h); }
    }

    // FindFirstFile reads the directory entry only: it never opens the file,
    // so a cloud placeholder is not hydrated. dwReserved0 holds the reparse
    // tag when (and only when) the entry has FILE_ATTRIBUTE_REPARSE_POINT.
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct WIN32_FIND_DATA
    {
        public uint dwFileAttributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME ftCreationTime;
        public System.Runtime.InteropServices.ComTypes.FILETIME ftLastAccessTime;
        public System.Runtime.InteropServices.ComTypes.FILETIME ftLastWriteTime;
        public uint nFileSizeHigh;
        public uint nFileSizeLow;
        public uint dwReserved0;
        public uint dwReserved1;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)]
        public string cFileName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)]
        public string cAlternateFileName;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr FindFirstFile(string lpFileName, out WIN32_FIND_DATA lpFindFileData);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool FindClose(IntPtr hFindFile);

    const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x400u;

    // The extended-length form of a full path (\\?\C:\..., \\?\UNC\server\...),
    // so a path over MAX_PATH still resolves.
    static string LongPath(string path)
    {
        if (path.StartsWith(@"\\?\")) return path;
        if (path.StartsWith(@"\\")) return @"\\?\UNC\" + path.Substring(2);
        return @"\\?\" + path;
    }

    // The reparse tag of the entry at path, 0 when it cannot be read or the
    // entry is not a reparse point.
    public static uint ReparseTag(string path)
    {
        WIN32_FIND_DATA data;
        IntPtr h = FindFirstFile(LongPath(path), out data);
        if (h == new IntPtr(-1)) return 0;
        FindClose(h);
        return (data.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 ? data.dwReserved0 : 0;
    }

    // A file reparse point (symlink, dedup, cloud placeholder, ...): recorded
    // with its tag and left out of the copy. File.GetAttributes reads the
    // entry's own attributes without following it. When they cannot be read
    // the file stays in the copy list, as before, and a failure there is
    // counted in "errors" -- one unreadable entry does not end the clone.
    static bool IsFileReparsePoint(string path, string rel, CloneResult result)
    {
        FileAttributes attrs;
        try { attrs = File.GetAttributes(path); }
        catch { return false; }
        if ((attrs & FileAttributes.ReparsePoint) == 0) return false;
        result.FileLinks[rel] = ReparseTag(path);
        return true;
    }

    // SetFileTime: set timestamps on an already-open handle (no extra open/close)
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetFileTime(
        IntPtr hFile,
        ref long lpCreationTime,
        IntPtr lpLastAccessTime,
        ref long lpLastWriteTime);

    // SetFileInformationByHandle: set basic info (attributes) on open handle
    const int FileBasicInfo = 0;
    [StructLayout(LayoutKind.Sequential)]
    struct FILE_BASIC_INFO
    {
        public long CreationTime;
        public long LastAccessTime;
        public long LastWriteTime;
        public long ChangeTime;
        public uint FileAttributes;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetFileInformationByHandle(
        IntPtr hFile, int FileInformationClass,
        ref FILE_BASIC_INFO lpFileInformation, int dwBufferSize);

    // Cache: query cluster size once per volume
    static uint _cachedClusterSize = 0;

    static uint GetClusterSize(FileStream fs)
    {
        if (_cachedClusterSize > 0) return _cachedClusterSize;
        INTEGRITY_INFO info;
        int ret;
        if (DeviceIoControl(fs.SafeFileHandle.DangerousGetHandle(),
            FSCTL_GET_INTEGRITY_INFORMATION, IntPtr.Zero, 0,
            out info, Marshal.SizeOf(typeof(INTEGRITY_INFO)), out ret, IntPtr.Zero))
        {
            _cachedClusterSize = info.ClusterSizeInBytes > 0 ? info.ClusterSizeInBytes : 4096u;
        }
        else
        {
            _cachedClusterSize = 4096u;
        }
        return _cachedClusterSize;
    }

    static bool CloneFileSingle(string src, string dst, uint clusterSize)
    {
        var fi = new FileInfo(src);
        if (!fi.Exists) return false;

        long creationFt = fi.CreationTimeUtc.ToFileTimeUtc();
        long lastWriteFt = fi.LastWriteTimeUtc.ToFileTimeUtc();
        var attrs = fi.Attributes;

        if (fi.Length == 0)
        {
            // Empty file: create, set timestamps + attrs via handle, close
            using (var fs = new FileStream(dst, FileMode.Create, FileAccess.ReadWrite, FileShare.None))
            {
                SetFileTime(fs.SafeFileHandle.DangerousGetHandle(),
                    ref creationFt, IntPtr.Zero, ref lastWriteFt);
            }
            try { File.SetAttributes(dst, attrs); } catch { }
            return true;
        }

        try
        {
            using (var sFs = new FileStream(src, FileMode.Open, FileAccess.Read, FileShare.Read))
            using (var dFs = new FileStream(dst, FileMode.Create, FileAccess.ReadWrite, FileShare.None))
            {
                uint cluster = clusterSize > 0 ? clusterSize : GetClusterSize(sFs);
                long size = fi.Length;
                long aligned = ((size + cluster - 1) / cluster) * cluster;

                dFs.SetLength(aligned);

                var dup = new DUPLICATE_EXTENTS_DATA
                {
                    FileHandle = sFs.SafeFileHandle.DangerousGetHandle(),
                    SourceFileOffset = 0,
                    TargetFileOffset = 0,
                    ByteCount = aligned
                };

                int ret;
                bool cloned = DeviceIoControl(
                    dFs.SafeFileHandle.DangerousGetHandle(),
                    FSCTL_DUPLICATE_EXTENTS_TO_FILE,
                    ref dup, Marshal.SizeOf(dup),
                    IntPtr.Zero, 0, out ret, IntPtr.Zero);

                if (cloned)
                {
                    dFs.SetLength(size);
                    dFs.Flush();

                    // Set timestamps on the ALREADY-OPEN handle (no extra open/close)
                    SetFileTime(dFs.SafeFileHandle.DangerousGetHandle(),
                        ref creationFt, IntPtr.Zero, ref lastWriteFt);
                }
                return cloned;
            }
            // Note: attributes set outside using to avoid ReadOnly blocking writes
        }
        catch
        {
            try { if (File.Exists(dst)) File.Delete(dst); } catch { }
            return false;
        }
    }

    /// <summary>
    /// Clone entire directory tree using parallel CoW block cloning.
    /// Excludes are directory names (e.g. ".git") or relative paths (e.g. ".claude/worktrees").
    /// </summary>
    public static CloneResult CloneDirectory(
        string srcDir, string dstDir, string[] excludes, int parallelism)
    {
        // Progress goes to stderr: stdout carries only the engine's JSON result.

        var result = new CloneResult();

        srcDir = Path.GetFullPath(srcDir).TrimEnd('\\', '/');
        dstDir = Path.GetFullPath(dstDir).TrimEnd('\\', '/');

        if (!Directory.Exists(dstDir))
            Directory.CreateDirectory(dstDir);

        // Build exclude sets: exact names, wildcard prefixes (e.g. "webcache_*"), and path patterns (e.g. ".claude/worktrees")
        var excludeSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var excludePrefixes = new List<string>();
        var excludePaths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        if (excludes != null)
        {
            foreach (var e in excludes)
            {
                var trimmed = e.TrimEnd('\\', '/');
                if (trimmed.Contains("\\") || trimmed.Contains("/"))
                {
                    excludePaths.Add(trimmed.Replace('/', '\\'));
                }
                else if (trimmed.EndsWith("*"))
                    excludePrefixes.Add(trimmed.Substring(0, trimmed.Length - 1));
                else
                    excludeSet.Add(trimmed);
            }
        }

        // Enumerate directories and files, filtering excludes and junctions
        var dirs = new List<string>();
        var files = new List<string>();
        // Track junction relative paths so we skip their children
        var junctionRels = new List<string>();
        // Track excluded dir names to only log the root match
        var skippedSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

        try
        {
            // Use manual recursion to detect junctions before descending
            var dirQueue = new Queue<string>();
            dirQueue.Enqueue(srcDir);

            while (dirQueue.Count > 0)
            {
                var current = dirQueue.Dequeue();
                foreach (var d in Directory.EnumerateDirectories(current))
                {
                    var rel = d.Substring(srcDir.Length + 1);

                    // Check excludes (recursive: any path component)
                    bool skip = false;
                    foreach (var part in rel.Split('\\', '/'))
                    {
                        if (excludeSet.Contains(part)) { skip = true; break; }
                        foreach (var prefix in excludePrefixes)
                        {
                            if (part.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                            { skip = true; break; }
                        }
                        if (skip) break;
                    }
                    // Check path-based excludes (e.g. ".claude/worktrees")
                    if (!skip)
                    {
                        var relNorm = rel.Replace('/', '\\');
                        foreach (var ep in excludePaths)
                        {
                            if (relNorm.Equals(ep, StringComparison.OrdinalIgnoreCase)
                                || relNorm.StartsWith(ep + "\\", StringComparison.OrdinalIgnoreCase))
                            { skip = true; break; }
                        }
                    }
                    if (skip)
                    {
                        // Log only if parent was not already skipped
                        bool parentSkipped = false;
                        foreach (var s in skippedSet)
                        {
                            if (rel.StartsWith(s + "\\") || rel.StartsWith(s + "/"))
                            { parentSkipped = true; break; }
                        }
                        if (!parentSkipped)
                        {
                            skippedSet.Add(rel);
                            result.Skipped.Add(rel);
                        }
                        continue;
                    }

                    // Detect junction / reparse point
                    var attrs = File.GetAttributes(d);
                    if ((attrs & FileAttributes.ReparsePoint) != 0)
                    {
                        string target = ResolveJunctionTarget(d) ?? d;
                        result.Junctions[rel] = target;
                        junctionRels.Add(rel);
                        // Do NOT recurse into junction
                        continue;
                    }

                    dirs.Add(rel);
                    dirQueue.Enqueue(d);
                }
            }

            // Enumerate files only from BFS-collected directories
            // (skipped dirs and junctions are already excluded from 'dirs')
            // Root directory files
            foreach (var f in Directory.EnumerateFiles(srcDir))
            {
                var relFile = Path.GetFileName(f);
                // a linked worktree's ".git" is a file naming its gitdir: never
                // copy it over the destination's own
                if (relFile.Equals(".git", StringComparison.OrdinalIgnoreCase)
                    || excludePaths.Contains(relFile)) { result.Skipped.Add(relFile); continue; }
                if (IsFileReparsePoint(f, relFile, result)) continue;
                files.Add(relFile);
            }
            // Subdirectory files
            foreach (var d in dirs)
            {
                var fullDir = Path.Combine(srcDir, d);
                foreach (var f in Directory.EnumerateFiles(fullDir))
                {
                    // a path exclude can name a single file (".claude/settings.local.json")
                    var relFile = Path.Combine(d, Path.GetFileName(f));
                    if (excludePaths.Contains(relFile)) { result.Skipped.Add(relFile); continue; }
                    if (IsFileReparsePoint(f, relFile, result)) continue;
                    files.Add(relFile);
                }
            }
        }
        catch (Exception ex)
        {
            result.ErrorMessage = "Enumeration error: " + ex.Message;
            return result;
        }

        // Create all directories first (fast, sequential)
        foreach (var rel in dirs)
        {
            var dst = Path.Combine(dstDir, rel);
            Directory.CreateDirectory(dst);
        }

        result.Total = files.Count;

        // Pre-cache cluster size from first file
        if (files.Count > 0 && _cachedClusterSize == 0)
        {
            try
            {
                using (var fs = new FileStream(
                    Path.Combine(srcDir, files[0]),
                    FileMode.Open, FileAccess.Read, FileShare.Read))
                {
                    GetClusterSize(fs);
                }
            }
            catch { _cachedClusterSize = 4096; }
        }
        uint cluster = _cachedClusterSize;

        int progress = 0;
        int cowOk = 0;
        int fallback = 0;
        int errors = 0;

        // Parallel file cloning
        Parallel.ForEach(files,
            new ParallelOptions { MaxDegreeOfParallelism = parallelism },
            rel =>
            {
                var src = Path.Combine(srcDir, rel);
                var dst = Path.Combine(dstDir, rel);

                // Compute folder key (up to 3 depth)
                string folderKey = ".";
                string relDir = Path.GetDirectoryName(rel);
                if (!string.IsNullOrEmpty(relDir))
                {
                    var segs = relDir.Split(new[] { '\\', '/' }, StringSplitOptions.RemoveEmptyEntries);
                    int depth = Math.Min(segs.Length, 3);
                    if (depth > 0) folderKey = string.Join("/", segs, 0, depth);
                }

                bool isCow = false;
                try
                {
                    // Ensure parent dir exists (for deeply nested files
                    // whose parent may not have been in directory enumeration)
                    var parentDir = Path.GetDirectoryName(dst);
                    if (!string.IsNullOrEmpty(parentDir) && !Directory.Exists(parentDir))
                        Directory.CreateDirectory(parentDir);

                    if (CloneFileSingle(src, dst, cluster))
                    {
                        Interlocked.Increment(ref cowOk);
                        isCow = true;
                    }
                    else
                    {
                        // Fallback: regular copy
                        File.Copy(src, dst, true);
                        Interlocked.Increment(ref fallback);
                    }
                }
                catch
                {
                    Interlocked.Increment(ref errors);
                }

                // Track per-folder stats: [0]=cow, [1]=fallback
                var stats = result.FolderStats.GetOrAdd(folderKey, k => new int[2]);
                if (isCow) Interlocked.Increment(ref stats[0]);
                else Interlocked.Increment(ref stats[1]);

                int p = Interlocked.Increment(ref progress);
                if (p % 50 == 0 || p == result.Total)
                {
                    int pct = (int)((long)p * 100 / result.Total);
                    Console.Error.Write("\r  [{0,3}%] {1} / {2} files  (CoW: {3}, fallback: {4})",
                        pct, p, result.Total, cowOk, fallback);
                }
            });

        Console.Error.WriteLine();

        result.CowSuccess = cowOk;
        result.Fallback = fallback;
        result.Errors = errors;
        return result;
    }
}
"@

# --- the compiled engine cache ---
# Key: sha256 of the C# source + PowerShell edition/version + .NET runtime
# version, so any change to the source or the host gives a new DLL and a stale
# one is never loaded. Dir: the request's cache_dir.
function Get-EngineKey {
    $text = "$EngineSource`n$($PSVersionTable.PSEdition)`n$($PSVersionTable.PSVersion)`n$([Environment]::Version)"
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { $hash = $sha.ComputeHash($utf8.GetBytes($text)) } finally { $sha.Dispose() }
    -join ($hash | ForEach-Object { $_.ToString('x2') })
}

function Import-Engine {
    # Returns $true when the type came from a cached DLL.
    if (([System.Management.Automation.PSTypeName]'RefsBlockClone').Type) { return $true }
    $dir = $cacheDir
    $dll = Join-Path $dir "cow-engine-$(Get-EngineKey).dll"
    if (Test-Path -LiteralPath $dll -PathType Leaf) {
        try { Add-Type -Path $dll; return $true }
        catch {
            # unloadable (truncated, wrong host): drop it and compile once more
            [Console]::Error.WriteLine("  engine cache: $dll does not load ($($_.Exception.Message)); recompiling")
            Remove-Item -LiteralPath $dll -Force -ErrorAction SilentlyContinue
        }
    }
    try {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        # compile to a private name, then rename: a concurrent create never
        # sees a half-written DLL, and the first rename wins
        $tmp = "$dll.$PID.$([guid]::NewGuid().ToString('N')).tmp"
        Add-Type -TypeDefinition $EngineSource -OutputAssembly $tmp -OutputType Library
        try { [System.IO.File]::Move($tmp, $dll) }
        catch { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
        if (-not ([System.Management.Automation.PSTypeName]'RefsBlockClone').Type) { Add-Type -Path $dll }
    } catch {
        [Console]::Error.WriteLine("  engine cache: $($_.Exception.Message); compiling in memory")
        if (-not ([System.Management.Automation.PSTypeName]'RefsBlockClone').Type) { Add-Type -TypeDefinition $EngineSource }
    }
    return $false
}

$cacheHit = Import-Engine

$result = [RefsBlockClone]::CloneDirectory([string]$req.source, [string]$req.destination, $exclude, $parallelism)

$err = [Console]::Error
if ($result.FolderStats.Count -gt 0) {
    $err.WriteLine("")
    $err.WriteLine("  --- Per-Folder Report (max 3 depth) ---")
    $err.WriteLine(("  {0,-50} {1,7} {2,10} {3,10}" -f "Folder", "Total", "CoW", "Fallback"))
    $sorted = $result.FolderStats.GetEnumerator() | Sort-Object { ($_.Value[0] + $_.Value[1]) } -Descending
    foreach ($entry in $sorted) {
        $err.WriteLine(("  {0,-50} {1,7} {2,10} {3,10}" -f $entry.Key, ($entry.Value[0] + $entry.Value[1]), $entry.Value[0], $entry.Value[1]))
    }
    $err.WriteLine("")
}

$junctions = [ordered]@{}
foreach ($j in $result.Junctions.GetEnumerator()) { $junctions[$j.Key.Replace('\', '/')] = $j.Value }
$fileLinks = [ordered]@{}
foreach ($l in $result.FileLinks.GetEnumerator()) { $fileLinks[$l.Key.Replace('\', '/')] = [uint64]$l.Value }
Out-Result ([ordered]@{
    total     = $result.Total
    cow       = $result.CowSuccess
    fallback  = $result.Fallback
    errors    = $result.Errors
    error     = $result.ErrorMessage
    junctions = $junctions
    file_links = $fileLinks
    skipped   = @($result.Skipped | ForEach-Object { $_.Replace('\', '/') })
    cache_hit = [bool]$cacheHit
}) $(if ($result.ErrorMessage) { 2 } else { 0 })
