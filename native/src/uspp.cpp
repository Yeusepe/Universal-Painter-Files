#include <Python.h>
#include "uspp.h"
#include <atomic>
#include <cstring>
#include <filesystem>
#include <limits>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>
#include <array>
#ifndef _WIN32
#include <dlfcn.h>
#endif

namespace {
static_assert(sizeof(uspp_buffer)==24,"ABI 1 buffer layout requires 64-bit pointers");
constexpr uint64_t max_buffer = 64ULL * 1024 * 1024;
constexpr uint64_t max_owned = 256ULL * 1024 * 1024;
std::mutex startup_mutex, buffer_mutex;
std::atomic<bool> ready{false};
PyObject *dispatcher = nullptr;
PyObject *runtime_paths = nullptr;
enum class RuntimeState { fresh, failed, owned };
RuntimeState runtime_state = RuntimeState::fresh;
std::string configured_home, configured_sdk;
thread_local std::array<char,65536> thread_error{};
thread_local size_t error_length=0;
struct Buffer { std::unique_ptr<uint8_t[]> data; uint64_t capacity; bool exposed=false; };
std::unordered_map<uint64_t, Buffer> buffers;
uint64_t next_buffer = 1, owned_bytes = 0;

struct Ref {
    PyObject *p;
    explicit Ref(PyObject *value=nullptr): p(value) {}
    ~Ref() { Py_XDECREF(p); }
    Ref(const Ref&)=delete;
    Ref& operator=(const Ref&)=delete;
};
struct Gil {
    PyGILState_STATE state;
    Gil(): state(PyGILState_Ensure()) { PyErr_Clear(); }
    ~Gil() { PyGILState_Release(state); }
};

bool forget_sdk_modules() {
    PyObject *modules=PyImport_GetModuleDict();
    Ref names(PyDict_Keys(modules)), prefix(PyUnicode_FromString("uspp."));
    if (!names.p || !prefix.p) return false;
    for (Py_ssize_t i=0; i<PyList_GET_SIZE(names.p); ++i) {
        PyObject *name=PyList_GET_ITEM(names.p,i);
        if (!PyUnicode_Check(name)) continue;
        bool root=PyUnicode_CompareWithASCIIString(name,"uspp")==0;
        auto child=PyUnicode_Tailmatch(name,prefix.p,0,PY_SSIZE_T_MAX,-1);
        if (PyErr_Occurred() || child<0) return false;
        if ((root || child) && PyDict_DelItem(modules,name)<0) return false;
    }
    return true;
}

std::string escaped(std::string_view text) {
    const char *hex="0123456789abcdef";
    std::string result;
    for (unsigned char c: text) {
        if (c=='"' || c=='\\') { result+='\\'; result+=static_cast<char>(c); }
        else if (c<32) { result+="\\u00"; result+=hex[c>>4]; result+=hex[c&15]; }
        else result+=static_cast<char>(c);
    }
    return result;
}
void save_error(const char *data,size_t length) noexcept {
    static const char fallback[]="{\"schema_version\":\"1.0\",\"kind\":\"uspp-native-error\",\"code\":\"FFI_ERROR_LIMIT\",\"message\":\"Error detail exceeded native limits\",\"category\":\"native_boundary\"}";
    if (length>thread_error.size()) { data=fallback; length=sizeof(fallback)-1; }
    std::memcpy(thread_error.data(),data,length); error_length=length;
}
uspp_status error(uspp_status status, const char *code, std::string_view message) noexcept {
    try {
        std::string text="{\"schema_version\":\"1.0\",\"kind\":\"uspp-native-error\",\"code\":\""+std::string(code)+"\",\"message\":\""+escaped(message)+"\",\"category\":\"native_boundary\"}";
        save_error(text.data(),text.size());
    } catch (...) {
        static const char fallback[]="{\"schema_version\":\"1.0\",\"kind\":\"uspp-native-error\",\"code\":\"FFI_MEMORY\",\"message\":\"Native allocation failed\",\"category\":\"native_boundary\"}";
        save_error(fallback,sizeof(fallback)-1);
    }
    return status;
}
uspp_status expose_python_runtime() {
#ifndef _WIN32
    // A locally dlopened ABI still needs Python symbols visible to extension modules.
    static void *runtime=nullptr;
    if (!runtime) {
        Dl_info module{};
        if (!dladdr(reinterpret_cast<const void*>(&Py_GetVersion),&module) || !module.dli_fname)
            return error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_LINK","Cannot identify the linked Python shared runtime");
        runtime=dlopen(module.dli_fname,RTLD_NOW | RTLD_GLOBAL | RTLD_NOLOAD);
        if (!runtime) {
            const char *detail=dlerror();
            return error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_LINK",detail ? detail : "Cannot expose linked Python extension symbols");
        }
    }
#endif
    return USPP_OK;
}
template<class Function> uspp_status boundary(Function fn) noexcept {
    try { return fn(); }
    catch (const std::bad_alloc&) {
        static const char text[]="{\"schema_version\":\"1.0\",\"kind\":\"uspp-native-error\",\"code\":\"FFI_MEMORY\",\"message\":\"Native allocation failed\",\"category\":\"native_boundary\"}";
        save_error(text,sizeof(text)-1); return USPP_LIMIT;
    }
    catch (const std::invalid_argument& exc) { return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT",exc.what()); }
    catch (...) { return error(USPP_INTERNAL,"FFI_INTERNAL","Unexpected native boundary failure"); }
}
std::string span(const char *data, uint64_t length, uint64_t maximum, bool optional=false) {
    if ((!data && length) || (!optional && (!data || !length)) || length>maximum)
        throw std::invalid_argument("Invalid input pointer or byte length");
    return length ? std::string(data,static_cast<size_t>(length)) : std::string();
}
// Decode paths before interpreter initialization without locale-dependent APIs.
std::wstring wide(const std::string& input) {
    std::wstring result;
    for (size_t i=0; i<input.size();) {
        unsigned char c=static_cast<unsigned char>(input[i++]);
        uint32_t value=0, minimum=0; size_t count=0;
        if (c<0x80) value=c;
        else if (c>=0xc2 && c<=0xdf) { value=c&31; count=1; minimum=0x80; }
        else if (c>=0xe0 && c<=0xef) { value=c&15; count=2; minimum=0x800; }
        else if (c>=0xf0 && c<=0xf4) { value=c&7; count=3; minimum=0x10000; }
        else throw std::invalid_argument("Path must contain strict UTF-8");
        if (count>input.size()-i) throw std::invalid_argument("Truncated UTF-8 path");
        for (size_t n=0; n<count; ++n) {
            unsigned char tail=static_cast<unsigned char>(input[i++]);
            if ((tail&0xc0)!=0x80) throw std::invalid_argument("Invalid UTF-8 continuation");
            value=(value<<6)|(tail&63);
        }
        if (!value || value<minimum || value>0x10ffff || (value>=0xd800 && value<=0xdfff))
            throw std::invalid_argument("Path must contain Unicode scalars without NUL");
        if (sizeof(wchar_t)==2 && value>0xffff) {
            value-=0x10000; result+=static_cast<wchar_t>(0xd800+(value>>10)); result+=static_cast<wchar_t>(0xdc00+(value&1023));
        } else result+=static_cast<wchar_t>(value);
    }
    return result;
}
std::string python_error() {
    PyObject *type=nullptr,*value=nullptr,*trace=nullptr;
    PyErr_Fetch(&type,&value,&trace);
    PyErr_NormalizeException(&type,&value,&trace);
    Ref t(type),v(value),tb(trace), text(value ? PyObject_Str(value) : nullptr);
    if (!text.p) { PyErr_Clear(); return "Python runtime operation failed"; }
    Ref bytes(PyUnicode_AsEncodedString(text.p,"utf-8","replace"));
    if (!bytes.p) { PyErr_Clear(); return "Python runtime operation failed"; }
    return std::string(PyBytes_AS_STRING(bytes.p),static_cast<size_t>(PyBytes_GET_SIZE(bytes.p))).substr(0,32768);
}
void release_buffer(uint64_t id) noexcept {
    std::lock_guard<std::mutex> lock(buffer_mutex);
    auto found=buffers.find(id);
    if (found!=buffers.end()) { owned_bytes-=found->second.capacity; buffers.erase(found); }
}
struct Reservation {
    uint64_t id=0;
    ~Reservation() { if (id) release_buffer(id); }
};
uspp_status reserve(uint64_t length,Reservation& slot) {
    if (length>max_buffer) return error(USPP_LIMIT,"FFI_BUFFER_LIMIT","Individual ABI buffer exceeds 64 MiB");
    if (!length) return USPP_OK;
    std::lock_guard<std::mutex> lock(buffer_mutex);
    if (buffers.size()>=4096 || length>max_owned-owned_bytes || next_buffer>=static_cast<uint64_t>(std::numeric_limits<int64_t>::max()))
        return error(USPP_LIMIT,"FFI_BUFFER_LIMIT","Outstanding native buffers exceed ABI limits");
    uint64_t id=(1ULL<<63)|next_buffer++;
    Buffer bytes{std::make_unique<uint8_t[]>(static_cast<size_t>(length)),length,false};
    buffers.emplace(id,std::move(bytes));
    owned_bytes+=length;
    slot.id=id;
    return USPP_OK;
}
uspp_status commit(Reservation& slot,const char *data,uint64_t length,uspp_buffer *out) {
    *out={nullptr,0,0};
    if (!length) return USPP_OK;
    std::lock_guard<std::mutex> lock(buffer_mutex);
    auto found=buffers.find(slot.id);
    if (found==buffers.end() || length>found->second.capacity) return error(USPP_INTERNAL,"FFI_PROTOCOL","SDK exceeded its reserved buffer");
    std::memcpy(found->second.data.get(),data,static_cast<size_t>(length));
    found->second.exposed=true;
    *out={found->second.data.get(),length,slot.id}; slot.id=0; return USPP_OK;
}
uspp_status own(const char *data, uint64_t length, uspp_buffer *out) {
    if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer pointer is NULL");
    *out={nullptr,0,0};
    Reservation slot;
    auto status=reserve(length,slot);
    return status ? status : commit(slot,data,length,out);
}
uspp_status call(const char *operation, uint64_t handle, PyObject *argument, PyObject *extra, uspp_buffer *buffer, uspp_handle *scalar,Reservation *slot=nullptr) {
    Ref op(PyUnicode_FromString(operation)), key(PyLong_FromUnsignedLongLong(handle));
    if (!op.p || !key.p) return error(USPP_INTERNAL,"FFI_PYTHON",python_error());
    Ref result(PyObject_CallFunctionObjArgs(dispatcher,op.p,key.p,argument ? argument : Py_None,extra ? extra : Py_None,nullptr));
    if (!result.p) return error(USPP_INTERNAL,"FFI_PYTHON",python_error());
    if (!PyTuple_Check(result.p) || PyTuple_GET_SIZE(result.p)!=3)
        return error(USPP_INTERNAL,"FFI_PROTOCOL","SDK dispatch protocol is invalid");
    long status=PyLong_AsLong(PyTuple_GET_ITEM(result.p,0));
    if (PyErr_Occurred() || status<0 || status>USPP_INTERNAL) return error(USPP_INTERNAL,"FFI_PROTOCOL",python_error());
    if (status) {
        PyObject *detail=PyTuple_GET_ITEM(result.p,2);
        if (PyBytes_Check(detail)) save_error(PyBytes_AS_STRING(detail),static_cast<size_t>(PyBytes_GET_SIZE(detail)));
        return static_cast<uspp_status>(status);
    }
    PyObject *value=PyTuple_GET_ITEM(result.p,1);
    if (buffer) {
        if (!PyBytes_Check(value)) return error(USPP_INTERNAL,"FFI_PROTOCOL","SDK did not return a byte buffer");
        return slot ? commit(*slot,PyBytes_AS_STRING(value),static_cast<uint64_t>(PyBytes_GET_SIZE(value)),buffer) : own(PyBytes_AS_STRING(value),static_cast<uint64_t>(PyBytes_GET_SIZE(value)),buffer);
    }
    if (scalar) {
        *scalar=PyLong_AsUnsignedLongLong(value);
        if (PyErr_Occurred()) return error(USPP_INTERNAL,"FFI_PROTOCOL",python_error());
    }
    return USPP_OK;
}
uspp_status simple(const char *operation, uint64_t handle) {
    if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
    Gil gil;
    return call(operation,handle,nullptr,nullptr,nullptr,nullptr);
}
uspp_status json_result(const char *operation, uint64_t handle, uspp_buffer *output, uint64_t arg=0) {
    if (!output) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer pointer is NULL");
    *output={nullptr,0,0};
    if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
    Gil gil;
    Ref value(PyLong_FromUnsignedLongLong(arg));
    if (!value.p) return error(USPP_LIMIT,"FFI_MEMORY",python_error());
    return call(operation,handle,value.p,nullptr,output,nullptr);
}
}

extern "C" {
uint32_t USPP_CALL uspp_abi_version(void) { return 0x00010000; }
uspp_status USPP_CALL uspp_initialize_v1(const char *home, uint64_t home_size, const char *sdk, uint64_t sdk_size) {
    return boundary([&]() -> uspp_status {
        std::string h=span(home,home_size,32768),s=span(sdk,sdk_size,32768);
        std::wstring wh=wide(h); wide(s);
        if (!std::filesystem::u8path(h).is_absolute() || !std::filesystem::u8path(s).is_absolute())
            throw std::invalid_argument("Python home and SDK path must be explicit absolute paths");
        std::lock_guard<std::mutex> lock(startup_mutex);
        if (ready.load()) return h==configured_home && s==configured_sdk ? USPP_OK : error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_CONFIG","Runtime is already initialized with different paths");
        if (runtime_state==RuntimeState::failed)
            return error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_INIT","Python startup failed; start a new host process");
        if (runtime_state==RuntimeState::fresh) {
            if (Py_IsInitialized()) return error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_EXISTS","ABI 1 requires its own standard-GIL CPython main interpreter; existing interpreters are not attached");
            uspp_status linked=expose_python_runtime();
            if (linked) return linked;
            configured_home=h;
            runtime_state=RuntimeState::failed;
            PyPreConfig pre; PyPreConfig_InitIsolatedConfig(&pre); pre.utf8_mode=1;
            PyStatus state=Py_PreInitialize(&pre);
            if (PyStatus_Exception(state)) return error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_INIT",state.err_msg ? state.err_msg : "Python preinitialization failed");
            PyConfig config; PyConfig_InitIsolatedConfig(&config);
            config.site_import=0; config.write_bytecode=0; config.parse_argv=0; config.install_signal_handlers=0;
            state=PyConfig_SetString(&config,&config.home,wh.c_str());
            if (!PyStatus_Exception(state)) state=Py_InitializeFromConfig(&config);
            std::string detail=PyStatus_Exception(state) ? (state.err_msg ? state.err_msg : "Python initialization failed") : "";
            PyConfig_Clear(&config);
            if (!detail.empty()) return error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_INIT",detail);
            runtime_state=RuntimeState::owned;
            PyEval_SaveThread();
        } else if (h!=configured_home) {
            return error(USPP_RUNTIME_ERROR,"FFI_RUNTIME_CONFIG","The owned Python runtime already uses a different home");
        }
        Gil gil;
        if (!runtime_paths) runtime_paths=PySequence_List(PySys_GetObject("path"));
        Ref path(PyUnicode_DecodeUTF8(s.data(),static_cast<Py_ssize_t>(s.size()),"strict"));
        Ref paths(runtime_paths ? PySequence_List(runtime_paths) : nullptr);
        if (!path.p || !paths.p || PyList_Insert(paths.p,0,path.p)<0 || PySys_SetObject("path",paths.p)<0 || !forget_sdk_modules())
            return error(USPP_RUNTIME_ERROR,"FFI_SDK_IMPORT",python_error());
        Ref imports(PyImport_ImportModule("importlib"));
        Ref invalidated(imports.p ? PyObject_CallMethod(imports.p,"invalidate_caches",nullptr) : nullptr);
        if (!invalidated.p) return error(USPP_RUNTIME_ERROR,"FFI_SDK_IMPORT",python_error());
        Ref module(PyImport_ImportModule("uspp._ffi"));
        Ref version(module.p ? PyObject_GetAttrString(module.p,"ABI_VERSION") : nullptr);
        if (!module.p || !version.p || PyLong_AsLong(version.p)!=1)
            return error(USPP_RUNTIME_ERROR,"FFI_SDK_VERSION",python_error());
        Ref candidate(PyObject_GetAttrString(module.p,"dispatch"));
        if (!candidate.p || !PyCallable_Check(candidate.p)) return error(USPP_RUNTIME_ERROR,"FFI_SDK_IMPORT",python_error());
        configured_sdk=std::move(s);
        dispatcher=candidate.p;
        candidate.p=nullptr;
        ready.store(true);
        return USPP_OK;
    });
}
static uspp_status open_handle(const char *operation,const char *path,uint64_t length,const char *policy,uint64_t policy_size,uspp_handle *output) {
    return boundary([&]() -> uspp_status {
        if (!output) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Archive output pointer is NULL");
        *output=0;
        std::string p=span(path,length,32768),cfg=span(policy,policy_size,65536,true); wide(p);
        if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
        Gil gil;
        Ref bytes(PyBytes_FromStringAndSize(p.data(),static_cast<Py_ssize_t>(p.size())));
        Ref options(cfg.empty() ? nullptr : PyBytes_FromStringAndSize(cfg.data(),static_cast<Py_ssize_t>(cfg.size())));
        if (!bytes.p || (!cfg.empty() && !options.p)) return error(USPP_LIMIT,"FFI_MEMORY",python_error());
        return call(operation,0,options.p,bytes.p,nullptr,output);
    });
}
uspp_status USPP_CALL uspp_open_v1(const char *path,uint64_t length,const char *policy,uint64_t policy_size,uspp_handle *output) {
    return open_handle("open",path,length,policy,policy_size,output);
}
uspp_status USPP_CALL uspp_project_open_v1(const char *path,uint64_t length,const char *policy,uint64_t policy_size,uspp_handle *output) {
    return open_handle("project_open",path,length,policy,policy_size,output);
}
uspp_status USPP_CALL uspp_project_open_spp_v1(const char *path,uint64_t length,const char *options,uint64_t options_size,uspp_handle *output) {
    return open_handle("project_open_spp",path,length,options,options_size,output);
}
static uspp_status project_request(const char *operation,uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out,uspp_handle *scalar=nullptr) {
    if (out) *out={nullptr,0,0};
    if (scalar) *scalar=0;
    if (!data || !length || length>max_buffer) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Project request must contain 1 through 64 MiB of CBOR");
    if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
    Gil gil;
    Ref request(PyBytes_FromStringAndSize(reinterpret_cast<const char*>(data),static_cast<Py_ssize_t>(length)));
    if (!request.p) return error(USPP_LIMIT,"FFI_MEMORY",python_error());
    return call(operation,h,request.p,nullptr,out,scalar);
}
uspp_status USPP_CALL uspp_project_info_v1(uspp_handle h,uspp_buffer *out) {
    return boundary([&]{
        if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL");
        static const uint8_t empty_map[]={0xa0};
        return project_request("project_info",h,empty_map,1,out);
    });
}
uspp_status USPP_CALL uspp_project_nodes_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_nodes",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_get_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_get",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_view_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_view",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_related_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_related",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_array_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_array",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_samples_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_samples",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_set_v1(uspp_handle h,const uint8_t *data,uint64_t length) {
    return boundary([&]{return project_request("project_set",h,data,length,nullptr);});
}
uspp_status USPP_CALL uspp_project_assets_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_assets",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_asset_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_buffer *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Output buffer is NULL"); return project_request("project_asset",h,data,length,out);});
}
uspp_status USPP_CALL uspp_project_image_open_v1(uspp_handle h,const uint8_t *data,uint64_t length,uspp_handle *out) {
    return boundary([&]{if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Stream output pointer is NULL"); return project_request("project_image_open",h,data,length,nullptr,out);});
}
uspp_status USPP_CALL uspp_project_image_info_v1(uspp_handle h,uspp_handle stream,uspp_buffer *out) {
    return boundary([&]{return json_result("image_info",h,out,stream);});
}
uspp_status USPP_CALL uspp_project_asset_export_v1(uspp_handle h,const uint8_t *data,uint64_t length) {
    return boundary([&]{return project_request("project_asset_export",h,data,length,nullptr);});
}
uspp_status USPP_CALL uspp_project_save_v1(uspp_handle h,const char *path,uint64_t length) {
    return boundary([&]() -> uspp_status {
        std::string p=span(path,length,32768); wide(p);
        if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
        Gil gil;
        Ref request(PyBytes_FromStringAndSize(p.data(),static_cast<Py_ssize_t>(p.size())));
        if (!request.p) return error(USPP_LIMIT,"FFI_MEMORY",python_error());
        return call("project_save",h,request.p,nullptr,nullptr,nullptr);
    });
}
uspp_status USPP_CALL uspp_close_v1(uspp_handle h) { return boundary([&]{return simple("close",h);}); }
uspp_status USPP_CALL uspp_cancel_v1(uspp_handle h) { return boundary([&]{return simple("cancel",h);}); }
uspp_status USPP_CALL uspp_reset_cancel_v1(uspp_handle h) { return boundary([&]{return simple("reset_cancel",h);}); }
uspp_status USPP_CALL uspp_manifest_v1(uspp_handle h,uspp_buffer *out) { return boundary([&]{return json_result("manifest",h,out);}); }
uspp_status USPP_CALL uspp_datasets_v1(uspp_handle h,uspp_buffer *out) { return boundary([&]{return json_result("datasets",h,out);}); }
uspp_status USPP_CALL uspp_members_v1(uspp_handle h,uspp_buffer *out) { return boundary([&]{return json_result("members",h,out);}); }
uspp_status USPP_CALL uspp_validate_v1(uspp_handle h,uint32_t flags,uspp_buffer *out) { return boundary([&]{return json_result("validate",h,out,flags);}); }
static uspp_status open_stream(const char *op,uspp_handle h,uint64_t index,uspp_handle *out) {
    if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Stream output pointer is NULL");
    *out=0;
    if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
    Gil gil; Ref arg(PyLong_FromUnsignedLongLong(index));
    if (!arg.p) return error(USPP_LIMIT,"FFI_MEMORY",python_error());
    return call(op,h,arg.p,nullptr,nullptr,out);
}
uspp_status USPP_CALL uspp_dataset_open_v1(uspp_handle h,uint64_t index,uspp_handle *out) { return boundary([&]{return open_stream("dataset_open",h,index,out);}); }
uspp_status USPP_CALL uspp_member_open_v1(uspp_handle h,uint64_t index,uspp_handle *out) { return boundary([&]{return open_stream("member_open",h,index,out);}); }
uspp_status USPP_CALL uspp_stream_read_v1(uspp_handle h,uspp_handle stream,uint64_t count,uspp_buffer *out) {
    return boundary([&]() -> uspp_status {
        if (!out) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Read output pointer is NULL");
        *out={nullptr,0,0};
        if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
        if (!count || count>max_buffer) return error(USPP_INVALID_ARGUMENT,"FFI_ARGUMENT","Read size must be 1 through 64 MiB");
        Reservation slot;
        auto status=reserve(count,slot);
        if (status) return status;
        Gil gil; Ref key(PyLong_FromUnsignedLongLong(stream)), amount(PyLong_FromUnsignedLongLong(count));
        if (!key.p || !amount.p) return error(USPP_LIMIT,"FFI_MEMORY",python_error());
        return call("read",h,key.p,amount.p,out,nullptr,&slot);
    });
}
uspp_status USPP_CALL uspp_stream_close_v1(uspp_handle h,uspp_handle stream) {
    return boundary([&]() -> uspp_status {
        if (!ready.load()) return error(USPP_NOT_INITIALIZED,"FFI_NOT_INITIALIZED","Initialize the ABI runtime first");
        Gil gil; Ref key(PyLong_FromUnsignedLongLong(stream));
        if (!key.p) return error(USPP_LIMIT,"FFI_MEMORY",python_error());
        return call("stream_close",h,key.p,nullptr,nullptr,nullptr);
    });
}
uspp_status USPP_CALL uspp_last_error_v1(uspp_handle h,uspp_buffer *out) {
    return boundary([&]() -> uspp_status {
        static const char ok[]="{\"schema_version\":\"1.0\",\"kind\":\"uspp-native-error\",\"code\":\"OK\",\"message\":\"\",\"category\":\"none\"}";
        return h ? json_result("error",h,out) : own(error_length ? thread_error.data() : ok,error_length ? error_length : sizeof(ok)-1,out);
    });
}
uspp_status USPP_CALL uspp_buffer_free_v1(uint64_t owner) {
    return boundary([&]() -> uspp_status {
        if (!owner) return USPP_OK;
        std::lock_guard<std::mutex> lock(buffer_mutex);
        auto found=buffers.find(owner);
        if (found==buffers.end() || !found->second.exposed) return error(USPP_INVALID_HANDLE,"FFI_INVALID_BUFFER","Buffer owner is invalid or already freed");
        owned_bytes-=found->second.capacity; buffers.erase(found); return USPP_OK;
    });
}
}
