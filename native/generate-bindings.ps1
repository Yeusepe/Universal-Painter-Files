param([string]$Clang = "clang")
$ErrorActionPreference = "Stop"
Push-Location (Split-Path $PSScriptRoot)
try {
    dotnet tool run ClangSharpPInvokeGenerator -- '@native/generate-bindings.rsp'
    if ($LASTEXITCODE -ne 0) { throw "C# FFI generation failed" }
    New-Item -ItemType Directory -Force bindings/ffi | Out-Null
    $declarations = & $Clang -E -P -x c -DUSPP_FFI native/include/uspp.h
    if ($LASTEXITCODE -ne 0) { throw "C FFI preprocessing failed" }
    [IO.File]::WriteAllLines((Join-Path $PWD 'bindings/ffi/uspp.h'), $declarations, [Text.UTF8Encoding]::new($false))
} finally {
    Pop-Location
}
