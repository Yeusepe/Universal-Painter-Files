using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using PeterO.Cbor;
using PeterO.Numbers;
using Uspp;
using Uspp.Generated;

unsafe class Program
{
    delegate int Reader(ulong project,byte* request,ulong length,uspp_buffer* output);
    delegate int Writer(ulong project,byte* request,ulong length);
    static void Require(bool value) { if (!value) throw new Exception("FFI consumer assertion failed"); }
    static byte[] Copy(uspp_buffer buffer)
    {
        try { byte[] value=new byte[checked((int)buffer.length)];Marshal.Copy((nint)buffer.data,value,0,value.Length);return value; }
        finally { NativeMethods.uspp_buffer_free_v1(buffer.owner); }
    }
    static void Check(int status)
    {
        if (status==0) return;
        uspp_buffer error;
        NativeMethods.uspp_last_error_v1(0,&error);
        throw new Exception(Encoding.UTF8.GetString(Copy(error)));
    }
    static ulong Open(string path,string? engine=null,string? python=null)
    {
        byte[] bytes=Encoding.UTF8.GetBytes(Path.GetFullPath(path));ulong handle;
        if (engine is null)
        {
            fixed(byte* p=bytes) Check(NativeMethods.uspp_project_open_v1((sbyte*)p,(ulong)bytes.Length,null,0,&handle));
        }
        else
        {
            byte[] options=JsonSerializer.SerializeToUtf8Bytes(new {engine,python_executable=python});
            fixed(byte* p=bytes, config=options)
                Check(NativeMethods.uspp_project_open_spp_v1((sbyte*)p,(ulong)bytes.Length,(sbyte*)config,(ulong)options.Length,&handle));
        }
        return handle;
    }
    static CBORObject Read(Reader read,ulong handle,object request)
    {
        byte[] bytes=CBORObject.FromObject(request).EncodeToBytes();uspp_buffer output;
        fixed(byte* p=bytes) Check(read(handle,p,(ulong)bytes.Length,&output));
        return CBORObject.DecodeFromBytes(Copy(output));
    }
    static void Set(ulong handle,object request)
        => Write(NativeMethods.uspp_project_set_v1,handle,request);
    static void Write(Writer write,ulong handle,object request)
    {
        byte[] bytes=CBORObject.FromObject(request).EncodeToBytes();
        fixed(byte* p=bytes) Check(write(handle,p,(ulong)bytes.Length));
    }
    static void ReadImage(ulong handle,string output)
    {
        CBORObject assets=Read(NativeMethods.uspp_project_assets_v1,handle,new {count=1024})["assets"];
        string? id=null;
        for (int i=0;i<assets.Count;i++) if (assets[i]["kind"].AsString()=="image") id=assets[i]["id"].AsString();
        Require(id is not null);
        Require(Read(NativeMethods.uspp_project_asset_v1,handle,new {id})["kind"].AsString()=="image");
        byte[] request=CBORObject.FromObject(new {id}).EncodeToBytes();ulong stream;
        fixed(byte* p=request) Check(NativeMethods.uspp_project_image_open_v1(handle,p,(ulong)request.Length,&stream));
        try
        {
            uspp_buffer info;
            Check(NativeMethods.uspp_project_image_info_v1(handle,stream,&info));
            CBORObject metadata=CBORObject.DecodeFromBytes(Copy(info));
            Require(metadata["image"]["width"].AsInt32()==2);
            Require(metadata["icc_profile"]["bytes"].GetByteString().SequenceEqual(new byte[]{73,67,67,0,255}));
            uspp_buffer pixels;
            Check(NativeMethods.uspp_stream_read_v1(handle,stream,64,&pixels));
            Require(Copy(pixels).SequenceEqual(new byte[]{10,20,30,255,40,50,60,128}));
        }
        finally { Check(NativeMethods.uspp_stream_close_v1(handle,stream)); }
        Write(NativeMethods.uspp_project_asset_export_v1,handle,new {id,output,format="pixels"});
        Require(File.ReadAllBytes(output).SequenceEqual(new byte[]{10,20,30,255,40,50,60,128}));
    }
    static void Main(string[] args)
    {
        if (args.Length is not (5 or 7)) throw new ArgumentException("FFISmoke LIBRARY PYTHON_HOME SDK_PATH INPUT OUTPUT [SPP_ENGINE ENGINE_PYTHON]");
        UsppRuntime.Initialize(args[0],args[1],args[2]);
        ulong handle=Open(args[3],args.Length==7 ? args[5] : null,args.Length==7 ? args[6] : null);string id,stroke;
        const string integer="340282366920938463463374607431768211463";
        try
        {
            uspp_buffer info;
            Check(NativeMethods.uspp_project_info_v1(handle,&info));
            Require(CBORObject.DecodeFromBytes(Copy(info))["datasets"].Count>0);
            ReadImage(handle,args[4]+".pixels");
            CBORObject layers=Read(NativeMethods.uspp_project_nodes_v1,handle,new {collection="layers",count=1});
            id=layers[0]["id"].AsString();Require(layers[0]["name"].AsString()=="Ink");
            Require(Read(NativeMethods.uspp_project_view_v1,handle,new {})["relations"]["texture_sets"]["count"].AsInt32()==1);
            string actions=Read(NativeMethods.uspp_project_related_v1,handle,new {id,relation="actions"})["id"].AsString();
            string fill=Read(NativeMethods.uspp_project_array_v1,handle,new {id=actions,count=1})["values"][0]["id"].AsString();
            string sources=Read(NativeMethods.uspp_project_view_v1,handle,new {id=fill})["relations"]["sources"]["id"].AsString();
            string uniform=Read(NativeMethods.uspp_project_array_v1,handle,new {id=sources,count=1})["values"][0]["id"].AsString();
            CBORObject binding=Read(NativeMethods.uspp_project_view_v1,handle,new {id=uniform})["channel_bindings"][0];
            Require(binding["semantic"].AsString()=="height" && binding["value"].AsDouble()==0.25);
            Set(handle,new {id,name="Generated FFI edit"});
            Set(handle,new {id,property="future:bytes",value=new byte[]{0,255,17}});
            Set(handle,new {id,property="future:integer",value=EInteger.FromString(integer)});
            Require(Read(NativeMethods.uspp_project_get_v1,handle,new {id,property="future:integer"})["value"].ToObject<EInteger>().ToString()==integer);
            Require(Read(NativeMethods.uspp_project_get_v1,handle,new {id,property="bits"})["raw"].GetByteString().SequenceEqual(Enumerable.Range(0,8).Select(i=>(byte)i)));
            stroke=Read(NativeMethods.uspp_project_nodes_v1,handle,new {collection="strokes"})[0]["id"].AsString();
            string array=Read(NativeMethods.uspp_project_get_v1,handle,new {id=stroke,property="points"})["id"].AsString();
            string point=Read(NativeMethods.uspp_project_array_v1,handle,new {id=array,start=0,count=1})["values"][0]["id"].AsString();
            Set(handle,new {id=point,property="pressure",value=0.375});
            CBORObject samples=Read(NativeMethods.uspp_project_samples_v1,handle,new {id=stroke,start=0,count=1024});
            Require(samples["count"].AsInt32()==1024);
            Require(MemoryMarshal.Cast<byte,float>(samples["pressure"].GetByteString())[0]==0.375f);
            Require(samples["tilt"].IsNull);
            byte[] output=Encoding.UTF8.GetBytes(Path.GetFullPath(args[4]));
            fixed(byte* p=output) Check(NativeMethods.uspp_project_save_v1(handle,(sbyte*)p,(ulong)output.Length));
        }
        finally { Check(NativeMethods.uspp_close_v1(handle)); }
        handle=Open(args[4]);
        try
        {
            Require(Read(NativeMethods.uspp_project_get_v1,handle,new {id})["name"].AsString()=="Generated FFI edit");
            Require(Read(NativeMethods.uspp_project_get_v1,handle,new {id,property="future:integer"})["value"].ToObject<EInteger>().ToString()==integer);
            Require(Read(NativeMethods.uspp_project_get_v1,handle,new {id,property="future:bytes"})["value"].GetByteString().SequenceEqual(new byte[]{0,255,17}));
            CBORObject samples=Read(NativeMethods.uspp_project_samples_v1,handle,new {id=stroke,start=0,count=1});
            Require(MemoryMarshal.Cast<byte,float>(samples["pressure"].GetByteString())[0]==0.375f);
        }
        finally { Check(NativeMethods.uspp_close_v1(handle)); }
        Console.WriteLine("Generated C# FFI: read/edit, bytes, integer, pen samples and save/reopen passed");
    }
}
