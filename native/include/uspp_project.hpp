#pragma once
#include "uspp.h"
#include <memory>
#include <string>
#include <vector>

namespace uspp {
struct Object;
struct ProjectLifetime;
class Node;

// One value interface preserves arbitrary source fields without per-feature classes.
class Value {
public:
    Value();
    std::string type() const;
    bool is_null() const;
    bool boolean() const;
    double number() const;
    std::string integer() const;
    std::string text() const;
    std::vector<unsigned char> bytes() const;
    long long size() const;
    Value at(long long index) const;
    Value get(const std::string& key) const;
    Value get(const Value& key) const;
    std::vector<Value> keys() const;
    Node node() const;
    static Value from_text(const std::string& value);
    static Value from_integer(const std::string& decimal);
    static Value from_number(double value);
    static Value from_boolean(bool value);
    static Value from_bytes(const std::vector<unsigned char>& value);
    static Value from_cbor(const std::vector<unsigned char>& value);
    std::vector<unsigned char> cbor() const;
protected:
    explicit Value(std::shared_ptr<Object> value);
    std::shared_ptr<Object> object;
    friend class Node;
    friend class Project;
    friend class Asset;
    friend class Stream;
};

class Node : public Value {
public:
    Node();
    std::string get_id() const;
    std::string get_kind() const;
    std::string get_name() const;
    void set_name(const std::string& name);
    Value get_properties() const;
    Value get_native() const;
    Value get_at(long long field) const;
    void set(const std::string& field, const Value& value);
    void set(const std::string& field, const std::string& value);
    void set(const std::string& field, double value);
    void set(const std::string& field, long long value);
    void set(const std::string& field, unsigned long long value);
    void set(const std::string& field, bool value);
    void set_at(long long field, const Value& value);
    Value related(const std::string& role) const;
    Value view() const;
    Value samples(long long start=0, long long count=1024) const;
private:
    explicit Node(std::shared_ptr<Object> value);
    friend class Value;
    friend class Project;
};

class Stream : public Value {
public:
    std::vector<unsigned char> read(long long count=1048576);
    void close();
private:
    explicit Stream(std::shared_ptr<Object> value);
    friend class Asset;
    friend class Project;
};

class Asset : public Value {
public:
    Asset();
    std::string get_id() const;
    std::string get_kind() const;
    Value info() const;
    Stream open() const;
    Value image() const;
    void export_file(const std::string& path, const std::string& format="raw",
                     const std::string& assimp_library="") const;
private:
    explicit Asset(std::shared_ptr<Object> value);
    friend class Project;
};

class Project : public Value {
public:
    static void configure(const std::string& python_home, const std::string& sdk_path);
    static void source_reader(const std::string& engine, const std::string& python_executable);
    static Project open(const std::string& path);
    Node get_root() const;
    std::vector<Node> get_layers() const;
    std::vector<Node> get_texture_sets() const;
    std::vector<Asset> get_assets() const;
    std::vector<Node> nodes(const std::string& after="", long long count=256) const;
    Value find(const std::string& id) const;
    Asset asset(const std::string& id) const;
    Stream open_dataset(const std::string& id) const;
    Stream open_member(const std::string& id) const;
    Value inventory() const;
    void save(const std::string& path);
    void close();
private:
    explicit Project(std::shared_ptr<Object> value);
    std::shared_ptr<ProjectLifetime> lifetime;
};
}
