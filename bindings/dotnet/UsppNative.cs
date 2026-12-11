using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;

namespace Uspp;

public enum UsppStatus : int
{
    Ok=0, InvalidArgument=1, InvalidHandle=2, InvalidData=3, IoError=4,
    Unsupported=5, Limit=6, Cancelled=7, Internal=8, NotInitialized=9, RuntimeError=10
}

public sealed class UsppException : Exception
{
    public UsppStatus Status { get; }
    public string DiagnosticJson { get; }
    internal UsppException(int status, string diagnostic) : base(diagnostic)
    { Status=(UsppStatus)status; DiagnosticJson=diagnostic; }
}

public static class UsppRuntime
{
    private static readonly object Gate = new();
    private static nint library;
    private static string? loadedPath;
    internal static bool Initialized { get; private set; }

    public static void Initialize(string libraryPath, string pythonHome, string sdkPath)
    {
        lock (Gate)
        {
            string path=Path.GetFullPath(libraryPath);
            if (library==0)
            {
                library=NativeLibrary.Load(path);
                loadedPath=path;
                NativeLibrary.SetDllImportResolver(typeof(Native).Assembly,
                    (name, _, _) => name=="uspp_native" ? library : 0);
            }
            else if (loadedPath!=path) throw new InvalidOperationException("One USPP native library is configured per process");
            byte[] home=Native.Utf8.GetBytes(Path.GetFullPath(pythonHome));
            byte[] sdk=Native.Utf8.GetBytes(Path.GetFullPath(sdkPath));
            if (Native.uspp_abi_version()!=0x00010000) throw new NotSupportedException("This binding requires USPP ABI 1.0");
            Native.Check(Native.uspp_initialize_v1(home,(ulong)home.Length,sdk,(ulong)sdk.Length));
            Initialized=true;
        }
    }
}

internal sealed class ArchiveHandle : SafeHandle
{
    internal ArchiveHandle(ulong id) : base(0,true) { SetHandle((nint)checked((long)id)); }
    public override bool IsInvalid => handle==0;
    protected override bool ReleaseHandle() => Native.CloseArchive((ulong)handle) is 0 or 2;
}

internal sealed class StreamHandle : SafeHandle
{
    // Keep the parent alive for GC. Explicit parent disposal still closes it;
    // SafeHandle marshalling pins both handles during an in-flight read.
    private readonly ArchiveHandle parent;
    private readonly ulong archiveId;
    internal StreamHandle(ulong id,ArchiveHandle owner) : base(0,true)
    { parent=owner; archiveId=(ulong)owner.DangerousGetHandle(); SetHandle((nint)checked((long)id)); }
    public override bool IsInvalid => handle==0;
    protected override bool ReleaseHandle()
    {
        int status=Native.CloseStream(archiveId,(ulong)handle);
        GC.KeepAlive(parent);
        return status is 0 or 2;
    }
}

public sealed class UsppArchive : IDisposable
{
    private readonly ArchiveHandle handle;
    private readonly int maxReadBytes=64*1024*1024;
    public UsppArchive(string path,string? archivePolicyJson=null)
    {
        if (!UsppRuntime.Initialized) throw new InvalidOperationException("Initialize UsppRuntime first");
        byte[] source=Native.Utf8.GetBytes(Path.GetFullPath(path));
        byte[]? policy=archivePolicyJson is null ? null : Native.Utf8.GetBytes(archivePolicyJson);
        Native.Check(Native.uspp_open_v1(source,(ulong)source.Length,policy,(ulong)(policy?.Length ?? 0),out ulong id));
        handle=new ArchiveHandle(id);
        if (archivePolicyJson is not null)
        {
            using var policyDocument=JsonDocument.Parse(archivePolicyJson);
            if (policyDocument.RootElement.TryGetProperty("max_read_bytes",out var limit))
                maxReadBytes=limit.GetInt32();
        }
    }
    public string ManifestJson()
    { Native.Check(Native.uspp_manifest_v1(handle,out var data)); return Native.Text(data); }
    public string DatasetsJson()
    { Native.Check(Native.uspp_datasets_v1(handle,out var data)); return Native.Text(data); }
    public string MembersJson()
    { Native.Check(Native.uspp_members_v1(handle,out var data)); return Native.Text(data); }
    public string ValidateJson(bool verifyPayloads=false,bool verifyRasterHashes=false)
    {
        uint flags=(verifyPayloads ? 1u : 0u)|(verifyRasterHashes ? 2u : 0u);
        Native.Check(Native.uspp_validate_v1(handle,flags,out var data)); return Native.Text(data);
    }
    public string LastErrorJson()
    { Native.Check(Native.LastArchiveError(handle,out var data)); return Native.Text(data); }
    public UsppStream OpenDataset(ulong index)
    { Native.Check(Native.uspp_dataset_open_v1(handle,index,out ulong id)); return new UsppStream(handle,id,maxReadBytes); }
    public UsppStream OpenMember(ulong index)
    { Native.Check(Native.uspp_member_open_v1(handle,index,out ulong id)); return new UsppStream(handle,id,maxReadBytes); }
    public void Cancel() => Native.Check(Native.uspp_cancel_v1(handle));
    public void ResetCancellation() => Native.Check(Native.uspp_reset_cancel_v1(handle));
    public void Dispose() => handle.Dispose();
}

public sealed class UsppStream : Stream
{
    private readonly ArchiveHandle owner;
    private readonly StreamHandle handle;
    private readonly int maxReadBytes;
    internal UsppStream(ArchiveHandle archive,ulong id,int readLimit)
    { owner=archive; handle=new StreamHandle(id,archive); maxReadBytes=readLimit; }
    public override bool CanRead => !handle.IsClosed && !owner.IsClosed;
    public override bool CanSeek => false;
    public override bool CanWrite => false;
    public override long Length => throw new NotSupportedException();
    public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
    public override int Read(byte[] buffer,int offset,int count)
    {
        ValidateBufferArguments(buffer,offset,count);
        ObjectDisposedException.ThrowIf(!CanRead,this);
        if (count==0) return 0;
        Native.Check(Native.uspp_stream_read_v1(owner,handle,(ulong)Math.Min(count,maxReadBytes),out var data));
        try
        {
            int length=checked((int)data.Length);
            if (length!=0) Marshal.Copy(data.Data,buffer,offset,length);
            return length;
        }
        finally { Native.uspp_buffer_free_v1(data.Owner); }
    }
    public override void Flush() => ObjectDisposedException.ThrowIf(!CanRead,this);
    public override long Seek(long offset,SeekOrigin origin) => throw new NotSupportedException();
    public override void SetLength(long value) => throw new NotSupportedException();
    public override void Write(byte[] buffer,int offset,int count) => throw new NotSupportedException();
    protected override void Dispose(bool disposing)
    {
        if (disposing) handle.Dispose();
        base.Dispose(disposing);
    }
}

internal static class Native
{
    internal static readonly UTF8Encoding Utf8=new(false,true);
    private const string Library="uspp_native";
    [StructLayout(LayoutKind.Sequential)]
    internal struct Buffer { internal nint Data; internal ulong Length; internal ulong Owner; }
    internal static byte[] Copy(Buffer value)
    {
        try
        {
            byte[] result=new byte[checked((int)value.Length)];
            if (result.Length!=0) Marshal.Copy(value.Data,result,0,result.Length);
            return result;
        }
        finally { uspp_buffer_free_v1(value.Owner); }
    }
    internal static string Text(Buffer value) => Utf8.GetString(Copy(value));
    internal static void Check(int status)
    {
        if (status==0) return;
        string diagnostic=LastThreadError(0,out var data)==0 ? Text(data) : "{\"code\":\"FFI_ERROR_UNAVAILABLE\"}";
        throw new UsppException(status,diagnostic);
    }
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern uint uspp_abi_version();
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_initialize_v1([In] byte[] home,ulong hlen,[In] byte[] sdk,ulong slen);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_open_v1([In] byte[] path,ulong length,[In] byte[]? policy,ulong policyLength,out ulong archive);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true,EntryPoint="uspp_close_v1")] internal static extern int CloseArchive(ulong archive);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_manifest_v1(ArchiveHandle archive,out Buffer result);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_datasets_v1(ArchiveHandle archive,out Buffer result);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_members_v1(ArchiveHandle archive,out Buffer result);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_validate_v1(ArchiveHandle archive,uint flags,out Buffer result);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_dataset_open_v1(ArchiveHandle archive,ulong index,out ulong stream);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_member_open_v1(ArchiveHandle archive,ulong index,out ulong stream);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_stream_read_v1(ArchiveHandle archive,StreamHandle stream,ulong count,out Buffer result);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true,EntryPoint="uspp_stream_close_v1")] internal static extern int CloseStream(ulong archive,ulong stream);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_cancel_v1(ArchiveHandle archive);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_reset_cancel_v1(ArchiveHandle archive);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true,EntryPoint="uspp_last_error_v1")] internal static extern int LastThreadError(ulong zero,out Buffer result);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true,EntryPoint="uspp_last_error_v1")] internal static extern int LastArchiveError(ArchiveHandle archive,out Buffer result);
    [DllImport(Library,CallingConvention=CallingConvention.Cdecl,ExactSpelling=true)] internal static extern int uspp_buffer_free_v1(ulong owner);
}
