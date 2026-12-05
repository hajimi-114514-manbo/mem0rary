# set-shortcut-aumid.ps1 - give a shortcut an AppUserModelID
#
# Why: a .lnk inherits its icon for the taskbar only when the running process
# publishes a matching AppUserModelID. WScript.Shell cannot write that property,
# and neither can the basic Shell.Application property bag, so this goes through
# the Windows Property System (IPropertyStore) directly.
#
# Must be ASCII-only: no BOM in .ps1 on this host means GBK decoding.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$ShortcutPath,
    [Parameter(Mandatory = $true)][string]$AppId
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path $ShortcutPath)) {
    Write-Host "shortcut not found: $ShortcutPath" -ForegroundColor Red
    exit 1
}

$code = @'
using System;
using System.Runtime.InteropServices;

[ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"),
 InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IPropertyStore
{
    void GetCount(out uint cProps);
    void GetAt(uint iProp, out PROPERTYKEY pkey);
    void GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);
    void SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);
    void Commit();
}

[StructLayout(LayoutKind.Sequential, Pack = 4)]
public struct PROPERTYKEY
{
    public Guid fmtid;
    public uint pid;
}

[StructLayout(LayoutKind.Sequential)]
public struct PROPVARIANT
{
    public ushort vt;
    public ushort wReserved1;
    public ushort wReserved2;
    public ushort wReserved3;
    public IntPtr p;
    public int p2;
}

[ComImport, Guid("00021401-0000-0000-C000-000000000046")]
class CShellLink { }

public static class AumidSetter
{
    // PKEY_AppUserModel_ID = {9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}, 5
    static PROPERTYKEY MakeKey()
    {
        PROPERTYKEY k = new PROPERTYKEY();
        k.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");
        k.pid = 5;
        return k;
    }

    [DllImport("ole32.dll")]
    static extern int PropVariantClear(ref PROPVARIANT pv);

    [DllImport("ole32.dll")]
    static extern int CoInitializeEx(IntPtr pvReserved, uint dwCoInit);

    public static void Set(string lnkPath, string appId)
    {
        CoInitializeEx(IntPtr.Zero, 2); // STA

        object obj = new CShellLink();
        IPersistFile pf = (IPersistFile)obj;
        pf.Load(lnkPath, 2); // STGM_READWRITE

        IPropertyStore store = (IPropertyStore)obj;
        PROPERTYKEY key = MakeKey();
        PROPVARIANT pv = new PROPVARIANT();
        pv.vt = 31; // VT_LPWSTR
        pv.p = Marshal.StringToCoTaskMemUni(appId);
        try
        {
            store.SetValue(ref key, ref pv);
            store.Commit();
        }
        finally
        {
            PropVariantClear(ref pv);
            Marshal.FreeCoTaskMem(pv.p);
        }

        pf.Save(lnkPath, true);
        Marshal.ReleaseComObject(obj);
    }
}

[ComImport, Guid("0000010b-0000-0000-C000-000000000046"),
 InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IPersistFile
{
    void GetClassID(out Guid pClassID);
    void IsDirty();
    void Load([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, uint dwMode);
    void Save([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, bool fRemember);
    void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string pszFileName);
    void GetCurFile(out IntPtr ppszFileName);
}
'@

try {
    if (-not ("AumidSetter" -as [type])) {
        Add-Type -TypeDefinition $code -Language CSharp
    }
    [AumidSetter]::Set($ShortcutPath, $AppId)
    Write-Host "AUMID set: $AppId -> $ShortcutPath" -ForegroundColor Green
} catch {
    Write-Host "failed: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
