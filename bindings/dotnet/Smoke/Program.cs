using System.Text;
using System.Text.Json;
using Uspp;

if (args.Length!=4) throw new ArgumentException("Usage: Smoke NATIVE_LIBRARY PYTHON_HOME SDK_PATH FIXTURE");
Status(UsppStatus.RuntimeError,()=>UsppRuntime.Initialize(args[0],args[1],Path.Combine(args[2],"missing-sdk")));
UsppRuntime.Initialize(args[0],args[1],args[2]);
UsppRuntime.Initialize(args[0],args[1],args[2]);
const long expected=2*1024*1024+257;
static void Require(bool value) { if (!value) throw new Exception("C# native binding assertion failed"); }
static void Status(UsppStatus expected,Action action)
{
    try { action(); throw new Exception("Expected a native failure"); }
    catch (UsppException error) { Require(error.Status==expected); Require(error.DiagnosticJson.Contains("code")); }
}
static void Throws<T>(Action action) where T : Exception
{
    try { action(); } catch (T) { return; }
    throw new Exception($"Expected {typeof(T).Name}");
}
using (var archive=new UsppArchive(args[3]))
{
    using var manifest=JsonDocument.Parse(archive.ManifestJson());
    Require(manifest.RootElement.GetProperty("format_version").GetInt32()==2);
    using var datasets=JsonDocument.Parse(archive.DatasetsJson());
    Require(datasets.RootElement.GetProperty("datasets")[0].GetProperty("path").GetString()=="paint/document.bin");
    Require(archive.MembersJson().Contains("unknown/retained.dat"));
    Status(UsppStatus.InvalidArgument,()=>archive.OpenDataset(ulong.MaxValue));
    Require(archive.LastErrorJson().Contains("index"));
    using (Stream member=archive.OpenMember(6))
    using (var reader=new StreamReader(member,Encoding.ASCII,false,128,leaveOpen:true))
        Require(reader.ReadToEnd()=="opaque extension");
    using (Stream stream=archive.OpenDataset(0))
    {
        Require(stream.CanRead && !stream.CanSeek && !stream.CanWrite);
        stream.Flush();
        byte[] bytes=Enumerable.Repeat((byte)0xcc,64).ToArray();
        Require(stream.Read(bytes,7,17)==17);
        Require(bytes.Take(7).All(value=>value==0xcc) && bytes.Skip(24).All(value=>value==0xcc));
        for (int i=0;i<17;i++) Require(bytes[7+i]==(byte)i);
        Throws<ArgumentNullException>(()=>Require(stream.Read(null!,0,1)==0));
        Throws<ArgumentOutOfRangeException>(()=>Require(stream.Read(bytes,-1,1)==0));
        Throws<ArgumentOutOfRangeException>(()=>Require(stream.Read(bytes,0,-1)==0));
        Throws<ArgumentException>(()=>Require(stream.Read(bytes,bytes.Length,1)==0));
        Throws<NotSupportedException>(()=>stream.Seek(0,SeekOrigin.Begin));
        Throws<NotSupportedException>(()=>_ = stream.Length);
        Throws<NotSupportedException>(()=>stream.Position=0);
        Throws<NotSupportedException>(()=>stream.SetLength(0));
        Throws<NotSupportedException>(()=>stream.Write(bytes,0,1));
        Require(stream.Read(bytes,bytes.Length,0)==0);
        stream.ReadExactly(bytes.AsSpan(7,4));
        for (int i=0;i<4;i++) Require(bytes[7+i]==17+i);
        Require(stream.ReadByte()==21);
        using var copy=new MemoryStream();
        stream.CopyTo(copy,32768);
        byte[] remaining=copy.ToArray();
        Require(remaining.LongLength==expected-22);
        for (int i=0;i<remaining.Length;i++) Require(remaining[i]==(byte)((i+22)%256));
        Require(stream.Read(bytes,3,9)==0 && stream.ReadByte()==-1);
        Throws<EndOfStreamException>(()=>stream.ReadExactly(bytes.AsSpan(0,1)));
        stream.Dispose();
        stream.Dispose();
        Require(!stream.CanRead);
        Throws<ObjectDisposedException>(()=>Require(stream.Read(bytes,0,0)==0));
        Throws<ObjectDisposedException>(()=>stream.Flush());
    }
    using var report=JsonDocument.Parse(archive.ValidateJson(true,true));
    Require(report.RootElement.GetProperty("validation").GetProperty("valid").GetBoolean());
    archive.Cancel();
    Status(UsppStatus.Cancelled,()=>archive.ManifestJson());
    archive.ResetCancellation();
    for (int i=0;i<500;i++) Require(archive.ManifestJson().Contains("format_version"));
}
using (var limited=new UsppArchive(args[3],"{\"max_read_bytes\":3}"))
using (Stream stream=limited.OpenMember(6))
using (var copy=new MemoryStream())
{
    stream.CopyTo(copy);
    Require(Encoding.ASCII.GetString(copy.ToArray())=="opaque extension");
}
Status(UsppStatus.IoError,()=>new UsppArchive(args[3]+".missing"));
Status(UsppStatus.InvalidArgument,()=>new UsppArchive(args[3],"{bad"));
Status(UsppStatus.Limit,()=>new UsppArchive(args[3],"{\"max_entries\":1}"));
var disposed=new UsppArchive(args[3]);
var child=disposed.OpenDataset(0);
disposed.Dispose();
Require(!child.CanRead);
Throws<ObjectDisposedException>(()=>Require(child.Read(new byte[1],0,1)==0));
child.Dispose();
await Task.WhenAll(Enumerable.Range(0,6).Select(_=>Task.Run(()=>
{
    using var archive=new UsppArchive(args[3]);
    using var stream=archive.OpenDataset(0);
    long offset=0;
    byte[] data=new byte[32768];
    for (;;)
    {
        int count=stream.Read(data,0,data.Length);
        if (count==0) break;
        for (int i=0;i<count;i++) Require(data[i]==(byte)((offset+i)%256));
        offset+=count;
    }
    Require(offset==expected);
})));
Console.WriteLine("C# P/Invoke smoke passed: System.IO.Stream, caller buffers, CopyTo, StreamReader, limits, ownership, errors, disposal, six concurrent handles");
