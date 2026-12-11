#include <Python.h>
#include "uspp_project.hpp"
#include <atomic>
#include <mutex>
#include <stdexcept>
#include <utility>
#include <filesystem>

namespace uspp {
namespace {
std::atomic<bool> configured{false};
struct Gil {
    PyGILState_STATE state;
    Gil() {
        if (!configured.load()) throw std::runtime_error("Configure the USPP runtime before opening projects");
        state=PyGILState_Ensure();
    }
    ~Gil() { PyGILState_Release(state); }
};
[[noreturn]] void python_error() {
    PyObject* error=PyErr_GetRaisedException();
    PyObject* message=error ? PyObject_Str(error) : nullptr;
    const char* text=message ? PyUnicode_AsUTF8(message) : nullptr;
    std::string result=error ? std::string(Py_TYPE(error)->tp_name)+": " : "Python error: ";
    result+=text ? text : "Operation failed";
    Py_XDECREF(message); Py_XDECREF(error); PyErr_Clear();
    throw std::runtime_error(result);
}
struct Ref {
    PyObject* p;
    explicit Ref(PyObject* value):p(value) { if (!p) python_error(); }
    ~Ref() { Py_DECREF(p); }
    Ref(const Ref&)=delete;
    PyObject* release() { auto result=p; p=Py_NewRef(Py_None); return result; }
};
PyObject* text(const std::string& value) { return PyUnicode_DecodeUTF8(value.data(),static_cast<Py_ssize_t>(value.size()),"strict"); }
std::string string(PyObject* value) {
    Py_ssize_t length=0;
    const char* bytes=PyUnicode_AsUTF8AndSize(value,&length);
    if (!bytes) python_error();
    return std::string(bytes,static_cast<size_t>(length));
}
PyObject* attr(PyObject* value,const char* name) { auto result=PyObject_GetAttrString(value,name); if (!result) python_error(); return result; }
PyObject* invoke(PyObject* value,const char* name,PyObject* args=nullptr,PyObject* kwargs=nullptr) {
    Ref method(attr(value,name)), empty(PyTuple_New(0));
    auto result=PyObject_Call(method.p,args ? args : empty.p,kwargs);
    if (!result) python_error();
    return result;
}
PyObject* module(const char* name) { auto value=PyImport_ImportModule(name); if (!value) python_error(); return value; }
}
struct Owner {
    std::recursive_mutex mutex;
    PyObject* project;
    bool closed=false;
    explicit Owner(PyObject* value):project(value) { Py_INCREF(project); }
    ~Owner() {
        Gil gil;
        if (!closed) { PyObject* result=PyObject_CallMethod(project,"close",nullptr); Py_XDECREF(result); PyErr_Clear(); }
        Py_DECREF(project);
    }
};
struct Object {
    std::shared_ptr<Owner> owner;
    PyObject* value;
    Object(std::shared_ptr<Owner> parent,PyObject* item):owner(std::move(parent)),value(item) {}
    ~Object() { Gil gil; Py_DECREF(value); }
};
struct ProjectLifetime {
    std::shared_ptr<Owner> owner;
    explicit ProjectLifetime(std::shared_ptr<Owner> value):owner(std::move(value)) {}
    ~ProjectLifetime() {
        std::lock_guard<std::recursive_mutex> lock(owner->mutex);
        Gil gil;
        if (!owner->closed) {
            PyObject* result=PyObject_CallMethod(owner->project,"close",nullptr);
            Py_XDECREF(result); PyErr_Clear(); owner->closed=true;
        }
    }
};
namespace {
// Lock before acquiring the GIL: a waiting caller must not block an active reader.
struct Access {
    std::unique_lock<std::recursive_mutex> lock;
    Gil gil;
    explicit Access(const std::shared_ptr<Object>& object):lock(object && object->owner ? std::unique_lock<std::recursive_mutex>(object->owner->mutex) : std::unique_lock<std::recursive_mutex>()) {
        if (object && object->owner && object->owner->closed) throw std::runtime_error("Project has been closed");
    }
};
PyObject* item(const std::shared_ptr<Object>& object) { return object ? object->value : Py_None; }
std::shared_ptr<Object> wrap(const std::shared_ptr<Object>& parent,PyObject* value) {
    if (!value) python_error();
    return std::make_shared<Object>(parent ? parent->owner : nullptr,value);
}
PyObject* select(PyObject* value,const std::string& key) {
    Ref name(text(key));
    if (PyDict_Check(value) || PyObject_HasAttrString(value,"keys")) {
        auto result=PyObject_GetItem(value,name.p); if (!result) python_error(); return result;
    }
    if (PyObject_HasAttrString(value,"get")) {
        Ref args(PyTuple_Pack(1,name.p)); return invoke(value,"get",args.p);
    }
    auto result=PyObject_GetAttr(value,name.p); if (!result) python_error(); return result;
}
std::vector<unsigned char> binary(PyObject* value) {
    if (PyLong_Check(value)) throw std::invalid_argument("An integer is not a byte buffer");
    Ref bytes(PyObject_Bytes(value));
    auto begin=reinterpret_cast<const unsigned char*>(PyBytes_AS_STRING(bytes.p));
    return std::vector<unsigned char>(begin,begin+PyBytes_GET_SIZE(bytes.p));
}
std::string reader_engine,reader_python;
}

Value::Value()=default;
Value::Value(std::shared_ptr<Object> value):object(std::move(value)) {}
std::string Value::type() const { Access access(object); return Py_TYPE(item(object))->tp_name; }
bool Value::is_null() const { Access access(object); return item(object)==Py_None; }
bool Value::boolean() const { Access access(object); if (!PyBool_Check(item(object))) throw std::invalid_argument("Value is not a boolean"); return item(object)==Py_True; }
double Value::number() const { Access access(object); double result=PyFloat_AsDouble(item(object)); if (PyErr_Occurred()) python_error(); return result; }
std::string Value::integer() const { Access access(object); if (!PyLong_Check(item(object)) || PyBool_Check(item(object))) throw std::invalid_argument("Value is not an integer"); Ref result(PyObject_Str(item(object))); return string(result.p); }
std::string Value::text() const { Access access(object); return string(item(object)); }
std::vector<unsigned char> Value::bytes() const { Access access(object); return binary(item(object)); }
long long Value::size() const { Access access(object); auto size=PyObject_Length(item(object)); if (size<0) python_error(); return size; }
Value Value::at(long long index) const { Access access(object); Ref key(PyLong_FromLongLong(index)); return Value(wrap(object,PyObject_GetItem(item(object),key.p))); }
Value Value::get(const std::string& key) const { Access access(object); return Value(wrap(object,select(item(object),key))); }
Value Value::get(const Value& key) const {
    Access access(object); PyObject* value=item(object);
    if (PyDict_Check(value) || PyObject_HasAttrString(value,"keys")) return Value(wrap(object,PyObject_GetItem(value,item(key.object))));
    if (PyObject_HasAttrString(value,"get")) { Ref args(PyTuple_Pack(1,item(key.object))); return Value(wrap(object,invoke(value,"get",args.p))); }
    auto result=PyObject_GetAttr(value,item(key.object)); return Value(wrap(object,result));
}
std::vector<Value> Value::keys() const {
    Access access(object); Ref keys(invoke(item(object),"keys")), iterator(PyObject_GetIter(keys.p));
    std::vector<Value> result;
    while (auto key=PyIter_Next(iterator.p)) result.push_back(Value(wrap(object,key)));
    if (PyErr_Occurred()) python_error();
    return result;
}
Node Value::node() const {
    Access access(object); Ref source(module("uspp.project")), type(attr(source.p,"Node"));
    int matches=PyObject_IsInstance(item(object),type.p);
    if (matches<0) python_error();
    if (!matches) throw std::invalid_argument("Value is not a source node");
    return Node(object);
}
Value Value::from_text(const std::string& value) { Gil gil; return Value(wrap(nullptr,uspp::text(value))); }
Value Value::from_integer(const std::string& decimal) {
    Gil gil; Ref value(uspp::text(decimal)), args(PyTuple_Pack(1,value.p));
    return Value(wrap(nullptr,PyObject_CallObject(reinterpret_cast<PyObject*>(&PyLong_Type),args.p)));
}
Value Value::from_number(double value) { Gil gil; return Value(wrap(nullptr,PyFloat_FromDouble(value))); }
Value Value::from_boolean(bool value) { Gil gil; return Value(wrap(nullptr,PyBool_FromLong(value))); }
Value Value::from_bytes(const std::vector<unsigned char>& value) { Gil gil; return Value(wrap(nullptr,PyBytes_FromStringAndSize(reinterpret_cast<const char*>(value.data()),value.size()))); }
Value Value::from_cbor(const std::vector<unsigned char>& value) {
    Gil gil; Ref cbor(module("cbor2")), raw(PyBytes_FromStringAndSize(reinterpret_cast<const char*>(value.data()),value.size())), args(PyTuple_Pack(1,raw.p));
    return Value(wrap(nullptr,invoke(cbor.p,"loads",args.p)));
}
std::vector<unsigned char> Value::cbor() const {
    Access access(object); Ref cbor(module("cbor2")), args(PyTuple_Pack(1,item(object))), bytes(invoke(cbor.p,"dumps",args.p)); return binary(bytes.p);
}

Node::Node()=default;
Node::Node(std::shared_ptr<Object> value):Value(std::move(value)) {}
std::string Node::get_id() const { Access access(object); Ref value(attr(item(object),"id")); return string(value.p); }
std::string Node::get_kind() const { Access access(object); Ref value(attr(item(object),"kind")); return string(value.p); }
std::string Node::get_name() const { Access access(object); Ref value(attr(item(object),"name")); return string(value.p); }
void Node::set_name(const std::string& name) { Access access(object); Ref value(uspp::text(name)); if (PyObject_SetAttrString(item(object),"name",value.p)<0) python_error(); }
Value Node::get_properties() const { Access access(object); return Value(wrap(object,attr(item(object),"properties"))); }
Value Node::get_native() const { Access access(object); return Value(wrap(object,attr(item(object),"native"))); }
Value Node::get_at(long long field) const { Access access(object); Ref index(PyLong_FromLongLong(field)), args(PyTuple_Pack(1,index.p)); return Value(wrap(object,invoke(item(object),"get",args.p))); }
void Node::set(const std::string& field,const Value& value) { Access access(object); Ref key(uspp::text(field)), args(PyTuple_Pack(2,key.p,item(value.object))), result(invoke(item(object),"set",args.p)); }
void Node::set(const std::string& field,const std::string& value) { set(field,Value::from_text(value)); }
void Node::set(const std::string& field,double value) { set(field,Value::from_number(value)); }
void Node::set(const std::string& field,long long value) { set(field,Value::from_integer(std::to_string(value))); }
void Node::set(const std::string& field,unsigned long long value) { set(field,Value::from_integer(std::to_string(value))); }
void Node::set(const std::string& field,bool value) { set(field,Value::from_boolean(value)); }
void Node::set_at(long long field,const Value& value) { Access access(object); Ref index(PyLong_FromLongLong(field)), args(PyTuple_Pack(2,index.p,item(value.object))), result(invoke(item(object),"set",args.p)); }
Value Node::related(const std::string& role) const { Access access(object); Ref key(uspp::text(role)), args(PyTuple_Pack(1,key.p)); return Value(wrap(object,invoke(item(object),"related",args.p))); }
Value Node::view() const { Access access(object); return Value(wrap(object,invoke(item(object),"view"))); }
Value Node::samples(long long start,long long count) const { Access access(object); Ref args(Py_BuildValue("(LL)",start,count)); return Value(wrap(object,invoke(item(object),"read_samples",args.p))); }

Stream::Stream(std::shared_ptr<Object> value):Value(std::move(value)) {}
std::vector<unsigned char> Stream::read(long long count) { Access access(object); if (count<1 || count>64LL*1024*1024) throw std::invalid_argument("Read size must be 1 through 64 MiB"); Ref args(Py_BuildValue("(L)",count)), result(invoke(item(object),"read",args.p)); return binary(result.p); }
void Stream::close() { Access access(object); Ref result(invoke(item(object),"close")); }
Asset::Asset()=default;
Asset::Asset(std::shared_ptr<Object> value):Value(std::move(value)) {}
std::string Asset::get_id() const { return get("id").text(); }
std::string Asset::get_kind() const { return get("kind").text(); }
Value Asset::info() const { Access access(object); return Value(wrap(object,invoke(item(object),"to_dict"))); }
Stream Asset::open() const { Access access(object); return Stream(wrap(object,invoke(item(object),"open"))); }
Value Asset::image() const { Access access(object); return Value(wrap(object,invoke(item(object),"image"))); }
void Asset::export_file(const std::string& path,const std::string& format,const std::string& library) const {
    Access access(object); Ref output(uspp::text(path)), args(PyTuple_Pack(1,output.p)), kwargs(PyDict_New()), fmt(uspp::text(format));
    if (PyDict_SetItemString(kwargs.p,"format",fmt.p)<0) python_error();
    if (!library.empty()) { Ref dll(uspp::text(library)); if (PyDict_SetItemString(kwargs.p,"assimp_library",dll.p)<0) python_error(); }
    Ref result(invoke(item(object),"export",args.p,kwargs.p));
}

Project::Project(std::shared_ptr<Object> value):Value(std::move(value)),lifetime(std::make_shared<ProjectLifetime>(object->owner)) {}
void Project::configure(const std::string& home,const std::string& sdk) {
    auto status=uspp_initialize_v1(home.data(),home.size(),sdk.data(),sdk.size());
    if (status) {
        uspp_buffer error{}; uspp_last_error_v1(0,&error);
        std::string message(reinterpret_cast<const char*>(error.data),static_cast<size_t>(error.length));
        uspp_buffer_free_v1(error.owner);
        throw std::runtime_error(message);
    }
    configured.store(true);
}
void Project::source_reader(const std::string& engine,const std::string& python) { Gil gil; reader_engine=engine; reader_python=python; }
Project Project::open(const std::string& path) {
    Gil gil; Ref sdk(module("uspp")), name(uspp::text(path)), args(PyTuple_Pack(1,name.p)), kwargs(PyDict_New());
    if (std::filesystem::u8path(path).extension()==".spp") {
        if (reader_engine.empty()) throw std::runtime_error("Configure the source reader once before opening SPP files");
        Ref backends(module("uspp.backends")), klass(attr(backends.p,"LegacyBackend")), engine(uspp::text(reader_engine)), python(uspp::text(reader_python)), backend_args(PyTuple_Pack(1,engine.p)), backend_kwargs(PyDict_New());
        if (PyDict_SetItemString(backend_kwargs.p,"python_executable",python.p)<0) python_error();
        Ref backend(PyObject_Call(klass.p,backend_args.p,backend_kwargs.p));
        if (PyDict_SetItemString(kwargs.p,"backend",backend.p)<0) python_error();
    }
    Ref project(invoke(sdk.p,"open",args.p,kwargs.p));
    auto owner=std::make_shared<Owner>(project.p);
    return Project(std::make_shared<Object>(std::move(owner),project.release()));
}
Node Project::get_root() const { Access access(object); return Value(wrap(object,attr(item(object),"root"))).node(); }
std::vector<Node> Project::get_layers() const {
    Access access(object); Ref values(attr(item(object),"layers")), iterator(PyObject_GetIter(values.p)); std::vector<Node> result;
    while (auto value=PyIter_Next(iterator.p)) result.push_back(Value(wrap(object,value)).node());
    if (PyErr_Occurred()) python_error(); return result;
}
std::vector<Node> Project::get_texture_sets() const {
    Access access(object); Ref values(attr(item(object),"texture_sets")), iterator(PyObject_GetIter(values.p)); std::vector<Node> result;
    while (auto value=PyIter_Next(iterator.p)) result.push_back(Value(wrap(object,value)).node());
    if (PyErr_Occurred()) python_error(); return result;
}
std::vector<Asset> Project::get_assets() const {
    Access access(object); Ref values(attr(item(object),"assets")), iterator(PyObject_GetIter(values.p)); std::vector<Asset> result;
    while (auto value=PyIter_Next(iterator.p)) result.push_back(Asset(wrap(object,value)));
    if (PyErr_Occurred()) python_error(); return result;
}
std::vector<Node> Project::nodes(const std::string& after,long long count) const {
    Access access(object); Ref kwargs(PyDict_New()), n(PyLong_FromLongLong(count));
    if (PyDict_SetItemString(kwargs.p,"count",n.p)<0) python_error();
    if (!after.empty()) { Ref id(uspp::text(after)); if (PyDict_SetItemString(kwargs.p,"after",id.p)<0) python_error(); }
    Ref values(invoke(item(object),"read_nodes",nullptr,kwargs.p)), iterator(PyObject_GetIter(values.p)); std::vector<Node> result;
    while (auto value=PyIter_Next(iterator.p)) result.push_back(Value(wrap(object,value)).node());
    if (PyErr_Occurred()) python_error(); return result;
}
Value Project::find(const std::string& id) const { Access access(object); Ref key(uspp::text(id)), args(PyTuple_Pack(1,key.p)); return Value(wrap(object,invoke(item(object),"get",args.p))); }
Asset Project::asset(const std::string& id) const { Access access(object); Ref key(uspp::text(id)), args(PyTuple_Pack(1,key.p)); return Asset(wrap(object,invoke(item(object),"asset",args.p))); }
Stream Project::open_dataset(const std::string& id) const { Access access(object); Ref key(uspp::text(id)), args(PyTuple_Pack(1,key.p)); return Stream(wrap(object,invoke(item(object),"open_dataset",args.p))); }
Stream Project::open_member(const std::string& id) const { Access access(object); Ref archive(attr(item(object),"archive")), key(uspp::text(id)), args(PyTuple_Pack(1,key.p)); return Stream(wrap(object,invoke(archive.p,"open_member",args.p))); }
Value Project::inventory() const {
    Access access(object); Ref archive(attr(item(object),"archive")), result(PyDict_New());
    Ref manifest(attr(archive.p,"manifest")), diagnostics(attr(item(object),"diagnostics"));
    if (PyDict_SetItemString(result.p,"manifest",manifest.p)<0 || PyDict_SetItemString(result.p,"diagnostics",diagnostics.p)<0) python_error();
    for (auto name:{"iter_datasets","iter_members"}) { Ref iterator(invoke(archive.p,name)), values(PySequence_List(iterator.p)); if (PyDict_SetItemString(result.p,name,values.p)<0) python_error(); }
    return Value(wrap(object,result.release()));
}
void Project::save(const std::string& path) { Access access(object); Ref name(uspp::text(path)), args(PyTuple_Pack(1,name.p)), result(invoke(item(object),"save",args.p)); }
void Project::close() { Access access(object); Ref result(invoke(item(object),"close")); object->owner->closed=true; }
}
