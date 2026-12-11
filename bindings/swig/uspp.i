%module uspp_objects
%{
#include "uspp_project.hpp"
#include <stdexcept>
%}

#define USPP_API
%include <std_string.i>
%include <std_vector.i>
%include <exception.i>
%include <attribute.i>
%exception {
    try { $action }
    catch (const std::exception& error) { SWIG_exception(SWIG_RuntimeError,error.what()); }
}

#ifdef SWIGCSHARP
// Counted UTF-8 preserves embedded NULs as well as Unicode. Input is pinned;
// output is freed by the module which allocated it.
%{
struct uspp_utf8 { const char* data; size_t length; };
static uspp_utf8 uspp_copy_text(const std::string& value) {
    char* data=static_cast<char*>(malloc(value.size()));
    if (!data && !value.empty()) {
        SWIG_CSharpSetPendingException(SWIG_CSharpOutOfMemoryException,"Cannot allocate text result");
        return {};
    }
    if (!value.empty()) memcpy(data,value.data(),value.size());
    return {data,value.size()};
}
static uspp_utf8 uspp_copy_text(const std::string* value) { return uspp_copy_text(*value); }
extern "C" SWIGEXPORT void SWIGSTDCALL uspp_text_free(const void* value) { free(const_cast<void*>(value)); }
%}
%typemap(ctype) std::string "uspp_utf8"
%typemap(ctype) const std::string& "uspp_utf8"
%typemap(imtype) std::string "$modulePINVOKE.Utf8Span"
%typemap(imtype) const std::string& "$modulePINVOKE.Utf8Span"
%typemap(csin, pre="    using var $csinput_text = new $modulePINVOKE.Utf8Input($csinput);") std::string "$csinput_text.Span"
%typemap(csin, pre="    using var $csinput_text = new $modulePINVOKE.Utf8Input($csinput);") const std::string& "$csinput_text.Span"
%typemap(in) std::string { $1.assign($input.data ? $input.data : "",$input.length); }
%typemap(in) const std::string& (std::string temporary) { temporary.assign($input.data ? $input.data : "",$input.length); $1=&temporary; }
%typemap(out, canthrow=1, null="uspp_utf8{}") std::string { $result=uspp_copy_text($1); }
%typemap(out, canthrow=1, null="uspp_utf8{}") const std::string& { $result=uspp_copy_text($1); }
%typemap(csout, excode=SWIGEXCODE) std::string {
    string result=$modulePINVOKE.ReadText($imcall);$excode
    return result;
}
%typemap(csout, excode=SWIGEXCODE) const std::string& {
    string result=$modulePINVOKE.ReadText($imcall);$excode
    return result;
}
%typemap(csvarout, excode=SWIGEXCODE2) const std::string& %{
    get { string result=$modulePINVOKE.ReadText($imcall);$excode return result; }
%}
%typemap(csvarin, excode=SWIGEXCODE2) const std::string& %{
    set { using var value_text = new $modulePINVOKE.Utf8Input(value); $imcall;$excode }
%}
%pragma(csharp) imclasscode=%{
  [global::System.Runtime.InteropServices.StructLayout(global::System.Runtime.InteropServices.LayoutKind.Sequential)]
  public struct Utf8Span { public global::System.IntPtr Data; public global::System.UIntPtr Length; }
  public sealed class Utf8Input : global::System.IDisposable {
    global::System.Runtime.InteropServices.GCHandle pin;
    public Utf8Span Span;
    public Utf8Input(string value) {
      byte[] bytes=new global::System.Text.UTF8Encoding(false,true).GetBytes(value);
      pin=global::System.Runtime.InteropServices.GCHandle.Alloc(bytes,global::System.Runtime.InteropServices.GCHandleType.Pinned);
      Span=new Utf8Span { Data=pin.AddrOfPinnedObject(), Length=(global::System.UIntPtr)bytes.Length };
    }
    public void Dispose() { pin.Free(); }
  }
  [global::System.Runtime.InteropServices.DllImport("uspp_objects_dotnet", EntryPoint="uspp_text_free")]
  static extern void FreeText(global::System.IntPtr data);
  public static string ReadText(Utf8Span value) {
    try {
      byte[] bytes=new byte[checked((int)value.Length.ToUInt64())];
      if (bytes.Length>0) global::System.Runtime.InteropServices.Marshal.Copy(value.Data,bytes,0,bytes.Length);
      return new global::System.Text.UTF8Encoding(false,true).GetString(bytes);
    } finally { FreeText(value.Data); }
  }
%}
%rename("%(camelcase)s", %$isfunction) "";
#define PROPERTY(Class,Type,Name,Getter) %attributeval(Class,Type,Name,Getter)
%attributestring(uspp::Node,std::string,Name,get_name,set_name);
%attributestring(uspp::Node,std::string,Id,get_id);
%attributestring(uspp::Node,std::string,Kind,get_kind);
PROPERTY(uspp::Node,uspp::Value,Properties,get_properties);
PROPERTY(uspp::Node,uspp::Value,Native,get_native);
PROPERTY(uspp::Project,uspp::Node,Root,get_root);
PROPERTY(uspp::Project,std::vector<uspp::Node>,Layers,get_layers);
PROPERTY(uspp::Project,std::vector<uspp::Node>,TextureSets,get_texture_sets);
PROPERTY(uspp::Project,std::vector<uspp::Asset>,Assets,get_assets);
%attributestring(uspp::Asset,std::string,Id,get_id);
%attributestring(uspp::Asset,std::string,Kind,get_kind);
#else
// Lua's number type cannot distinguish these overloads from floating-point input.
%ignore uspp::Node::set(const std::string&, long long);
%ignore uspp::Node::set(const std::string&, unsigned long long);
%attributestring(uspp::Node,std::string,name,get_name,set_name);
%attributestring(uspp::Node,std::string,id,get_id);
%attributestring(uspp::Node,std::string,kind,get_kind);
%attributeval(uspp::Node,uspp::Value,properties,get_properties);
%attributeval(uspp::Node,uspp::Value,native,get_native);
%attributeval(uspp::Project,uspp::Node,root,get_root);
%attributeval(uspp::Project,std::vector<uspp::Node>,layers,get_layers);
%attributeval(uspp::Project,std::vector<uspp::Node>,texture_sets,get_texture_sets);
%attributeval(uspp::Project,std::vector<uspp::Asset>,assets,get_assets);
%attributestring(uspp::Asset,std::string,id,get_id);
%attributestring(uspp::Asset,std::string,kind,get_kind);
#endif

%ignore uspp::Object;
%ignore uspp::ProjectLifetime;
%include "uspp_project.hpp"
#ifdef SWIGCSHARP
%rename("%s", %$isfunction) "";
#endif
%template(ByteBuffer) std::vector<unsigned char>;
%template(NodeList) std::vector<uspp::Node>;
%template(ValueList) std::vector<uspp::Value>;
%template(AssetList) std::vector<uspp::Asset>;
