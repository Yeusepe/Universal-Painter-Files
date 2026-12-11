-- LuaJIT FFI consumer. Install lua-cbor; the SDK supplies declarations, not a Lua model.
-- luajit example.lua DECLARATIONS LIBRARY PYTHON_HOME SDK_PATH INPUT OUTPUT [SPP_OPTIONS_FILE]
local ffi = require "ffi"
local cbor = require "cbor"
local file = assert(io.open(arg[1], "rb"))
ffi.cdef(file:read("*a")); file:close()
local sdk = ffi.load(arg[2])
-- Lua has one string type. Use text for request keys/IDs and explicit bytes for pixels/data.
cbor.type_encoders.string = cbor.type_encoders.utf8string
local bytes_mt = { __tocbor = function(v) return cbor.type_encoders.bytestring(v.data) end }
local function bytes(v) return setmetatable({data=v}, bytes_mt) end

local function copy(buffer)
  local ok, value = pcall(ffi.string, buffer[0].data, tonumber(buffer[0].length))
  sdk.uspp_buffer_free_v1(buffer[0].owner)
  assert(ok, value)
  return value
end
local function check(status)
  if status == 0 then return end
  local message = ffi.new("uspp_buffer[1]")
  sdk.uspp_last_error_v1(0, message)
  error(copy(message))
end
local function read(method, handle, request)
  local encoded, output = cbor.encode(request), ffi.new("uspp_buffer[1]")
  check(sdk[method](handle, encoded, #encoded, output))
  return cbor.decode(copy(output))
end
local function set(handle, request)
  local encoded = cbor.encode(request)
  check(sdk.uspp_project_set_v1(handle, encoded, #encoded))
end
local function open(path, options)
  local handle = ffi.new("uspp_handle[1]")
  if options then
    check(sdk.uspp_project_open_spp_v1(path, #path, options, #options, handle))
  else
    check(sdk.uspp_project_open_v1(path, #path, nil, 0, handle))
  end
  return handle[0]
end

check(sdk.uspp_initialize_v1(arg[3], #arg[3], arg[4], #arg[4]))
local options
if arg[7] then
  local config=assert(io.open(arg[7],"rb")); options=config:read("*a"); config:close()
end
local handle = open(arg[5],options)
local id, stroke
local ok, message = pcall(function()
  local info=ffi.new("uspp_buffer[1]")
  check(sdk.uspp_project_info_v1(handle,info))
  assert(#cbor.decode(copy(info)).datasets > 0)
  local assets=read('uspp_project_assets_v1',handle,{count=1024}).assets
  local image
  for _,asset in ipairs(assets) do if asset.kind == 'image' then image=asset.id end end
  assert(image)
  assert(read('uspp_project_asset_v1',handle,{id=image}).kind == 'image')
  local request=cbor.encode({id=image})
  local stream=ffi.new('uspp_handle[1]')
  check(sdk.uspp_project_image_open_v1(handle,request,#request,stream))
  local pixels=ffi.new('uspp_buffer[1]')
  local image_ok,image_error=pcall(function()
    local info=ffi.new('uspp_buffer[1]')
    check(sdk.uspp_project_image_info_v1(handle,stream[0],info))
    local metadata=cbor.decode(copy(info))
    assert(metadata.image.width == 2 and metadata.icc_profile.bytes == 'ICC\0\255')
    check(sdk.uspp_stream_read_v1(handle,stream[0],64,pixels))
    assert(copy(pixels) == string.char(10,20,30,255,40,50,60,128))
  end)
  sdk.uspp_stream_close_v1(handle,stream[0]); assert(image_ok,image_error)
  local layer = read("uspp_project_nodes_v1", handle, {collection="layers",count=1})[1]
  assert(layer.name == "Ink"); id=layer.id
  assert(read("uspp_project_view_v1",handle,{}).relations.texture_sets.count == 1)
  local actions=read("uspp_project_related_v1",handle,{id=id,relation="actions"})
  local fill=read("uspp_project_array_v1",handle,{id=actions.id,count=1}).values[1]
  local sources=read("uspp_project_view_v1",handle,{id=fill.id}).relations.sources
  local uniform=read("uspp_project_array_v1",handle,{id=sources.id,count=1}).values[1]
  local binding=read("uspp_project_view_v1",handle,{id=uniform.id}).channel_bindings[1]
  assert(binding.semantic == "height" and binding.value == 0.25)
  set(handle, {id=id,name="Lua FFI edit"})
  set(handle, {id=id,property="future:bytes",value=bytes("\0\255\17")})
  -- An exact large integer is a standard CBOR bignum, never a rounded Lua number.
  set(handle, {id=id,property="future:integer",value=cbor.tagged(2,bytes("\1"..string.rep("\0",15).."\7"))})
  stroke=read("uspp_project_nodes_v1",handle,{collection="strokes"})[1].id
  local points=read("uspp_project_get_v1",handle,{id=stroke,property="points"})
  local point=read("uspp_project_array_v1",handle,{id=points.id,start=0,count=1}).values[1]
  set(handle, {id=point.id,property="pressure",value=0.375})
  local samples=read("uspp_project_samples_v1",handle,{id=stroke,start=0,count=1})
  local pressure=ffi.new("float[1]"); ffi.copy(pressure,samples.pressure,4)
  assert(pressure[0] == 0.375 and samples.count == 1 and samples.tilt == cbor.null)
  check(sdk.uspp_project_save_v1(handle,arg[6],#arg[6]))
end)
sdk.uspp_close_v1(handle); assert(ok,message)
handle=open(arg[6])
ok,message=pcall(function()
  assert(read("uspp_project_get_v1",handle,{id=id}).name == "Lua FFI edit")
  assert(read("uspp_project_get_v1",handle,{id=id,property="future:bytes"}).value == "\0\255\17")
  local samples=read("uspp_project_samples_v1",handle,{id=stroke,start=0,count=1})
  local pressure=ffi.new("float[1]"); ffi.copy(pressure,samples.pressure,4); assert(pressure[0] == 0.375)
end)
sdk.uspp_close_v1(handle); assert(ok,message)
print("LuaJIT FFI: read/edit, bytes, bignum, samples and save/reopen passed")
