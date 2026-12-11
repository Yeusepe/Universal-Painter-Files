"""Machine-readable results on stdout; progress and diagnostics on stderr."""
import argparse
import sys
import tempfile
from . import Archive, ArchivePolicy, DecodePolicy, USPPError, __version__
from ._documents import load_document
from .exporters import _write_json, export_data, export_json, extract_members, extract_rasters, inspection
from .models import plain


def _positive(value):
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return result


def _stderr(text):
    safe = "".join(char if char in "\n\t" or ord(char) >= 32 and not 127 <= ord(char) < 160
                   else f"\\x{ord(char):02x}" for char in text)
    print(safe, file=sys.stderr, end="" if safe.endswith("\n") else "\n")


def _parser():
    parser = argparse.ArgumentParser(prog="uspp", description="Inspect and extract USPP archive data")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("inspect", "validate", "export-json", "export-data", "extract-rasters", "extract-members", "plan", "build", "pack", "convert",
                    "inspect-semantic", "plan-export", "export", "rewrite", "plan-edit", "apply-edit", "select-values", "probe-painter", "prepare-capture", "capture-painter", "discover-resources", "inspect-embedded-resources", "extract-embedded-resource", "inspect-embedded-image"):
        p = sub.add_parser(command)
        p.add_argument("input")
        p.add_argument("--json", action="store_true", help="Emit a versioned JSON result envelope")
        if command == "probe-painter":
            p.add_argument("--port", type=_positive, default=60041)
            p.add_argument("--expected-pid", type=_positive)
        if command == "prepare-capture":
            p.add_argument("--scope", required=True, help="JSON selecting one native material/stack and channels/tiles")
            p.add_argument("--settings", required=True, help="Versioned capture settings with explicit image interpretations")
            p.add_argument("-o", "--output", required=True, help="New directory for the native copy and capture proof")
        if command == "capture-painter":
            p.add_argument("--prepared", required=True, help="Previously prepared source-bound native capture directory")
            p.add_argument("--executable", required=True, help="Caller-configured Painter executable to launch in an owned process")
            p.add_argument("--capture-timeout-ms", type=_positive)
            p.add_argument("--capture-memory-bytes", type=_positive)
            p.add_argument("--capture-temp-bytes", type=_positive)
            p.add_argument("-o", "--output", required=True, help="New evaluated-image bundle directory")
        if command == "select-values":
            p.add_argument("--selections", required=True, help="Versioned JSON dataset and native field/item paths")
            p.add_argument("-o", "--output", help="Write the versioned selected-value document to a new file")
            p.add_argument("--embed-binary", action="store_true")
            p.add_argument("--max-embed-bytes", type=_positive, default=1024**2)
            p.add_argument("--decode-max-bytes", type=_positive, default=DecodePolicy().max_bytes)
            p.add_argument("--decode-timeout-ms", type=_positive, default=DecodePolicy().max_milliseconds)
        if command == "discover-resources":
            p.add_argument("--dataset", action="append", dest="dataset_paths")
            p.add_argument("--max-candidates", type=_positive, default=1024)
            p.add_argument("--cursor", help="Opaque continuation cursor from the preceding discovery page")
            p.add_argument("--include-values", action="store_true", help="Include bounded base64 native identifiers")
            p.add_argument("--max-embed-bytes", type=_positive, default=1024**2)
            p.add_argument("--decode-max-bytes", type=_positive, default=DecodePolicy().max_bytes)
            p.add_argument("--decode-timeout-ms", type=_positive, default=DecodePolicy().max_milliseconds)
            p.add_argument("-o", "--output", help="Write the discovery document to a new file")
        if command in ("inspect-embedded-resources", "extract-embedded-resource", "inspect-embedded-image"):
            p.add_argument("--decode-max-bytes", type=_positive, default=DecodePolicy().max_bytes)
            p.add_argument("--decode-timeout-ms", type=_positive, default=DecodePolicy().max_milliseconds)
        if command == "inspect-embedded-resources":
            p.add_argument("--include-values", action="store_true", help="Include bounded base64 UTF-16 resource identifiers")
            p.add_argument("--max-embed-bytes", type=_positive, default=1024**2)
            p.add_argument("-o", "--output", help="Write the versioned embedded-resource inventory to a new file")
        if command == "extract-embedded-resource":
            p.add_argument("--resource-id", required=True, help="Source-bound resource ID from the embedded inventory")
            p.add_argument("--part", choices=("payload", "metadata"), default="payload")
            p.add_argument("--max-output-bytes", type=_positive)
            p.add_argument("-o", "--output", required=True, help="New file containing exact native resource bytes")
        if command == "inspect-embedded-image":
            selector = p.add_mutually_exclusive_group(required=True)
            selector.add_argument("--resource-id")
            selector.add_argument("--dataset", help="Explicit logical dataset, including an image absent from resources.toc")
            p.add_argument("--embed-pixels", action="store_true", help="Include bounded canonical image samples as base64")
            p.add_argument("--max-embed-bytes", type=_positive, default=1024**2)
        if command in ("rewrite", "plan-edit", "apply-edit"):
            p.add_argument("--compression", choices=("preserve", "stored", "deflated"))
            p.add_argument("--write-max-output-bytes", type=_positive)
            p.add_argument("--write-max-changed-bytes", type=_positive)
            p.add_argument("--write-timeout-ms", type=_positive)
        if command == "plan-edit":
            p.add_argument("--edits", required=True, help="Versioned JSON rename_layer requests")
            p.add_argument("-o", "--output", help="Save the content-bound edit plan")
        if command in ("plan-edit", "apply-edit"):
            p.add_argument("--decode-max-bytes", type=_positive)
            p.add_argument("--decode-timeout-ms", type=_positive)
        if command == "apply-edit":
            p.add_argument("--plan", required=True)
            p.add_argument("--allow-lossy", action="store_true")
        if command in ("rewrite", "apply-edit"):
            p.add_argument("-o", "--output", required=True)
        if command == "inspect-semantic":
            p.add_argument("--dataset", action="append", dest="dataset_paths")
            p.add_argument("--decode-max-bytes", type=_positive, default=DecodePolicy().max_bytes)
            p.add_argument("--decode-timeout-ms", type=_positive, default=DecodePolicy().max_milliseconds)
        if command in ("plan-export", "export"):
            p.add_argument("--image-interpretations", help="Caller assertions about exact image bytes, color/alpha, and components")
            p.add_argument("--resource-map", help="Caller-selected resource-bundle file mappings; never read from the archive")
            p.add_argument("--evaluated-images", help="Explicit source-bound evaluated image bundle for texture or MaterialX output")
        if command == "plan-export":
            p.add_argument("--format", choices=_EXPORT_FORMATS, required=True)
            p.add_argument("--scope", required=True, help="JSON selecting converter-specific data; dataset-csv accepts datasets and columns")
            p.add_argument("-o", "--output", help="Save the reviewable export plan")
        if command == "export":
            p.add_argument("--plan", required=True)
            p.add_argument("--allow-lossy", action="store_true")
            p.add_argument("-o", "--output", required=True)
        if command in ("plan", "build", "pack", "convert", "prepare-capture"):
            p.add_argument("--backend", required=True, help="Caller-configured SDK-compatible uspp_tool.py")
            p.add_argument("--backend-python", help="Python interpreter with optional native engine dependencies")
            p.add_argument("--backend-timeout-ms", type=_positive)
            p.add_argument("--backend-memory-bytes", type=_positive)
            p.add_argument("--backend-temp-bytes", type=_positive)
            p.add_argument("--backend-output-bytes", type=_positive)
        if command == "plan":
            p.add_argument("--target-painter", required=True)
            p.add_argument("--source-format", choices=("uspp", "spp"), default="uspp")
            p.add_argument("-o", "--output", help="Save a reviewable content-bound plan")
        if command in ("build", "convert"):
            p.add_argument("--plan", required=True, help="Previously saved conversion plan")
            p.add_argument("--target-painter", help="Assert the target recorded in the plan")
            p.add_argument("--allow-lossy", action="store_true", help="Approve the losses recorded by the supplied plan")
        if command == "validate":
            p.add_argument("--verify-payloads", action="store_true")
            p.add_argument("--verify-hashes", action="store_true")
        if command == "export-json":
            p.add_argument("--include-source-paths", action="store_true")
        if command in ("inspect", "export-json"):
            if command == "inspect":
                p.add_argument("--decode", action="store_true", help="Inspect HBO dataset payloads")
            else:
                p.add_argument("--no-decode", action="store_false", dest="decode", default=True)
            p.add_argument("--dataset", action="append", dest="dataset_paths", help="Select exact datasets for HBO inspection")
            p.add_argument("--embed-binary", action="store_true", help="Embed decoded binary values as bounded base64")
            p.add_argument("--max-embed-bytes", type=_positive, default=1024**2)
            p.add_argument("--decode-max-bytes", type=_positive, default=DecodePolicy().max_bytes)
            p.add_argument("--decode-timeout-ms", type=_positive, default=DecodePolicy().max_milliseconds)
        if command == "export-data":
            p.add_argument("--node-records", action="store_true", help="Stream all native nodes to gzip JSONL instead of retaining complete trees")
            p.add_argument("--source-format", choices=("uspp", "spp"), default="uspp")
            p.add_argument("--backend", help="Caller-configured uspp_tool.py; required for native SPP input")
            p.add_argument("--backend-python", help="Interpreter with the native engine dependencies")
            p.add_argument("--decode-max-bytes", type=_positive, default=DecodePolicy().max_bytes)
            p.add_argument("--decode-timeout-ms", type=_positive, default=DecodePolicy().max_milliseconds)
            p.add_argument("--decode-max-nodes", type=_positive, default=DecodePolicy().max_nodes)
            p.add_argument("--decode-max-items", type=_positive, default=DecodePolicy().max_items)
        if command in ("export-json", "export-data", "extract-rasters", "extract-members", "build", "pack", "convert"):
            p.add_argument("-o", "--output", required=True)
        if command == "extract-rasters":
            p.add_argument("--request-id", action="append", dest="request_ids")
        if command == "extract-members":
            p.add_argument("--member", action="append", dest="members")
    return parser


def _backend_action(args):
    from dataclasses import replace
    from .backends import BackendPolicy, ConversionPlan, LegacyBackend
    if args.command == "export-data":
        backend = LegacyBackend(args.backend, python_executable=args.backend_python,
            decode_policy=DecodePolicy(max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms,
                                       max_nodes=args.decode_max_nodes, max_items=args.decode_max_items))
        return backend.export_data(args.input, args.output, node_records=args.node_records)
    plan = ConversionPlan.load(args.plan) if args.command in ("build", "convert") else None
    policy = BackendPolicy(**plan.to_dict()["policies"]["backend"]) if plan else BackendPolicy()
    overrides = {name: value for name, value in {
        "max_milliseconds": args.backend_timeout_ms, "max_memory_bytes": args.backend_memory_bytes,
        "max_temp_bytes": args.backend_temp_bytes, "max_output_bytes": args.backend_output_bytes}.items() if value is not None}
    policy = replace(policy, **overrides)
    archive_policy = ArchivePolicy(**plan.to_dict()["policies"]["archive"]) if plan else ArchivePolicy()
    decode_policy = DecodePolicy(**plan.to_dict()["policies"]["decode"]) if plan else DecodePolicy()
    backend = LegacyBackend(args.backend, python_executable=args.backend_python,
                            policy=policy, archive_policy=archive_policy, decode_policy=decode_policy)
    if args.command == "plan":
        plan = backend.plan_native(args.input, args.target_painter) if args.source_format == "spp" else backend.plan(args.input, args.target_painter)
        if args.output:
            plan.save(args.output)
        return dict(status=plan.status, plan=plan.to_dict(), diagnostics=plain(plan.diagnostics))
    if plan and args.target_painter is not None and backend._target(args.target_painter) != plan.payload["target_painter"]:
        raise USPPError("STALE_PLAN", "Requested target disagrees with the reviewed plan", category="unsupported")
    if args.command == "pack":
        return backend.pack(args.input, args.output).to_dict()
    method = backend.convert if args.command == "convert" else backend.build
    return method(args.input, plan, args.output, allow_lossy=args.allow_lossy).to_dict()


def _prepare_capture_action(args):
    from dataclasses import replace
    from .backends import BackendPolicy, LegacyBackend
    from .evaluation import TextureScope
    from .painter_capture import CaptureSettings, prepare_capture
    try:
        config = load_document(args.settings)
        if not isinstance(config, dict) or set(config) != {"schema_version", "settings"} or config["schema_version"] != "1.0":
            raise ValueError("capture settings need schema_version 1.0 and a settings object")
        settings = CaptureSettings(**config["settings"])
        scope = TextureScope(**load_document(args.scope))
        policy = replace(BackendPolicy(), **{name: value for name, value in {
            "max_milliseconds": args.backend_timeout_ms, "max_memory_bytes": args.backend_memory_bytes,
            "max_temp_bytes": args.backend_temp_bytes, "max_output_bytes": args.backend_output_bytes}.items() if value is not None})
        backend = LegacyBackend(args.backend, python_executable=args.backend_python,
                                policy=policy)
    except (TypeError, ValueError) as exc:
        raise USPPError("CAPTURE_CONFIGURATION", str(exc)) from exc
    with Archive.open(args.input) as archive:
        job = prepare_capture(archive, scope, args.output, backend=backend, settings=settings)
    return dict(status="success", prepared=job.to_dict(), diagnostics=[])


def _capture_painter_action(args):
    from dataclasses import replace
    from .backends import BackendPolicy
    from .painter_capture import PreparedCapture
    from .painter_execution import capture_painter
    job = PreparedCapture.load(args.prepared)
    policy = replace(BackendPolicy(max_memory_bytes=8 * 1024**3,
        max_milliseconds=job.payload["policies"]["export"]["max_milliseconds"]), **{name: value for name, value in {
        "max_milliseconds": args.capture_timeout_ms, "max_memory_bytes": args.capture_memory_bytes,
        "max_temp_bytes": args.capture_temp_bytes}.items() if value is not None})
    with Archive.open(args.input, policy=ArchivePolicy(**plain(job.payload["policies"]["archive"]))) as archive:
        result = capture_painter(archive, args.prepared, args.output, executable=args.executable, process_policy=policy)
    return dict(status="success", capture=result, diagnostics=[])


def _data_export_scope(args, plan, scope_type):
    if args.image_interpretations or args.resource_map or args.evaluated_images:
        raise ValueError("Selected format does not use external image or resource options")
    return scope_type(**load_document(args.scope)) if plan is None else None


def _image_export_inputs(args, plan):
    from .evaluation import CapturedImageProvider, ImageInterpretation, TextureScope
    if args.evaluated_images and args.image_interpretations:
        raise ValueError("Evaluated image bundles carry their own exact image interpretations")
    if args.resource_map and not args.evaluated_images:
        raise ValueError("Image export needs evaluated-images to use a resource map")
    assertions = {}
    if args.image_interpretations:
        config = load_document(args.image_interpretations)
        if not isinstance(config, dict) or set(config) != {"schema_version", "images"} or config["schema_version"] != "1.0" or not isinstance(config["images"], dict):
            raise ValueError("Image interpretations need schema_version 1.0 and an images object")
        assertions = {path: ImageInterpretation(**values) for path, values in config["images"].items()}
    if args.evaluated_images:
        from .evaluation_bundle import EvaluationBundle, EvaluationBundleProvider
        from .resources import FileResourceResolver, ResourcePolicy
        recorded = plan.payload["provider"].get("resolver", {}) if plan else {}
        policy = ResourcePolicy(**recorded.get("policy", {}))
        resolver = FileResourceResolver.from_file(args.resource_map, policy=policy) if args.resource_map else FileResourceResolver({}, policy=policy)
        provider = EvaluationBundleProvider(EvaluationBundle.load(args.evaluated_images), resolver)
    else:
        if plan and plan.payload["provider"].get("id") == "uspp-evaluation-bundle":
            raise USPPError("EVALUATION_BUNDLE_REQUIRED", "Execution requires the selected --evaluated-images bundle and caller resource map", category="missing_resource")
        provider = CapturedImageProvider(assertions)
    scope = TextureScope(**load_document(args.scope)) if plan is None else None
    return scope, provider


def _texture_export(args, plan, options):
    from .converters.texture_bundle import TextureBundleConverter
    scope, provider = _image_export_inputs(args, plan)
    return TextureBundleConverter(**options), scope, provider


def _materialx_export(args, plan, options):
    from .converters.materialx import MaterialXConverter, MaterialXSettings
    settings = MaterialXSettings(**(plan.payload["converter"].get("target_settings", {}) if plan else {}))
    scope, provider = _image_export_inputs(args, plan)
    return MaterialXConverter(settings=settings, **options), scope, provider


def _csv_export(args, plan, options):
    from .converters.dataset_csv import DatasetCsvConverter, DatasetCsvScope
    return DatasetCsvConverter(**options), _data_export_scope(args, plan, DatasetCsvScope), None


def _resource_export(args, plan, options):
    from .converters.resource_bundle import ResourceBundleConverter, ResourceScope
    from .resources import FileResourceResolver, ResourcePolicy
    if args.image_interpretations or args.evaluated_images:
        raise ValueError("Resource bundles do not use evaluated images or image interpretations")
    policy = ResourcePolicy(**(plan.payload["provider"].get("policy", {}) if plan else {}))
    provider = FileResourceResolver.from_file(args.resource_map, policy=policy) if args.resource_map else FileResourceResolver({}, policy=policy)
    scope = ResourceScope.from_dict(load_document(args.scope)) if plan is None else None
    return ResourceBundleConverter(**options), scope, provider


def _embedded_png_export(args, plan, options):
    from .converters.embedded_png import EmbeddedPngConverter, EmbeddedPngScope
    return EmbeddedPngConverter(**options), _data_export_scope(args, plan, EmbeddedPngScope), None


_EXPORT_FORMATS = {
    "texture-bundle": _texture_export,
    "materialx": _materialx_export,
    "dataset-csv": _csv_export,
    "resource-bundle": _resource_export,
    "embedded-png": _embedded_png_export,
}


def _export_action(args):
    from .converters.base import ExportPlan
    from .models import ExportPolicy
    plan = ExportPlan.load(args.plan) if args.command == "export" else None
    name = plan.payload["converter"]["id"] if plan else args.format
    configure = _EXPORT_FORMATS.get(name)
    if configure is None:
        raise USPPError("CONVERTER_UNAVAILABLE", "No built-in CLI converter supports this target", category="unsupported")
    recorded = plan.payload["policies"] if plan else {}
    try:
        archive_policy = ArchivePolicy(**recorded.get("archive", {}))
        options = dict(policy=ExportPolicy(**recorded.get("export", {})),
                       decode_policy=DecodePolicy(**recorded.get("decode", {})))
        converter, scope, provider = configure(args, plan, options)
    except (TypeError, ValueError) as exc:
        raise USPPError("EXPORT_CONFIGURATION", str(exc)) from exc
    with Archive.open(args.input, policy=archive_policy) as archive:
        if plan is None:
            plan = converter.analyze(archive, scope, provider=provider)
            if args.output:
                plan.save(args.output)
            return dict(status=plan.status, plan=plan.to_dict(), diagnostics=plain(plan.diagnostics))
        return converter.convert(archive, plan, args.output, provider=provider, allow_lossy=args.allow_lossy)


def _write_action(args):
    from dataclasses import replace
    from .writer import ArchiveWriter, EditPlan, RenameLayer, WritePolicy
    plan = EditPlan.load(args.plan) if args.command == "apply-edit" else None
    policies = plan.to_dict()["policies"] if plan else {}
    policy = WritePolicy(**policies.get("write", {}))
    overrides = {key: value for key, value in {
        "max_output_bytes": args.write_max_output_bytes, "max_changed_bytes": args.write_max_changed_bytes,
        "max_milliseconds": args.write_timeout_ms}.items() if value is not None}
    policy = replace(policy, **overrides)
    decode = DecodePolicy(**policies.get("decode", {}))
    if args.command != "rewrite":
        decode = replace(decode, **{key: value for key, value in {
            "max_bytes": args.decode_max_bytes, "max_milliseconds": args.decode_timeout_ms}.items() if value is not None})
    writer = ArchiveWriter(policy=policy, decode_policy=decode,
                           compression=args.compression or (plan.payload["compression"] if plan else "preserve"))
    with Archive.open(args.input, policy=ArchivePolicy(**policies.get("archive", {}))) as archive:
        if args.command == "rewrite":
            return writer.rewrite(archive, args.output)
        if args.command == "plan-edit":
            config = load_document(args.edits)
            try:
                if not isinstance(config, dict) or set(config) != {"schema_version", "edits"} or config["schema_version"] != "1.0" or not isinstance(config["edits"], list):
                    raise ValueError("edit requests need schema_version 1.0 and an edits array")
                edits = [RenameLayer.from_dict(e) for e in config["edits"]]
                plan = writer.plan(archive, edits)
            except (ValueError, TypeError) as exc:
                raise USPPError("EDIT_CONFIGURATION", str(exc)) from exc
            if args.output:
                plan.save(args.output)
            return dict(status=plan.status, plan=plan.to_dict(), diagnostics=plain(plan.diagnostics))
        return writer.apply(archive, plan, args.output, allow_lossy=args.allow_lossy)


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "export-data":
        if args.source_format == "spp" and not args.backend:
            parser.error("Native SPP data export requires --backend")
        if args.source_format == "uspp" and (args.backend or args.backend_python):
            parser.error("Backend options apply to --source-format spp")
    decode_options = {}
    if args.command in ("inspect", "export-json"):
        if args.command == "export-json" and not args.decode and (args.embed_binary or args.dataset_paths):
            parser.error("--no-decode cannot be combined with --embed-binary or --dataset")
        decode_options = dict(decode=args.decode or bool(args.dataset_paths) or args.embed_binary,
                              dataset_paths=args.dataset_paths, embed_binary=args.embed_binary,
                              max_embed_bytes=args.max_embed_bytes,
                              decode_policy=DecodePolicy(max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms))
    diagnostics, data, status = [], None, "success"
    code = 0
    try:
        if args.command == "probe-painter":
            from .painter_remote import PainterRemote
            try:
                remote = PainterRemote(args.input, port=args.port, expected_pid=args.expected_pid)
            except (ValueError, TypeError) as exc:
                raise USPPError("PAINTER_CONFIGURATION", str(exc)) from exc
            data = remote.probe().to_dict()
        elif args.command == "export-data" and args.source_format == "spp":
            data = _backend_action(args)
            status, diagnostics = data["status"], data["diagnostics"]
        elif args.command == "capture-painter":
            data = _capture_painter_action(args)
        elif args.command == "prepare-capture":
            data = _prepare_capture_action(args)
        elif args.command in ("rewrite", "plan-edit", "apply-edit"):
            data = _write_action(args)
            status, diagnostics = data["status"], data.get("diagnostics", [])
        elif args.command in ("plan-export", "export"):
            data = _export_action(args)
            status, diagnostics = data["status"], data.get("diagnostics", [])
        elif args.command in ("plan", "build", "pack", "convert"):
            data = _backend_action(args)
            status, diagnostics = data["status"], data.get("diagnostics", [])
        else:
            data, status, diagnostics = _archive_action(args, decode_options)
        code = {"invalid": 2, "unsupported": 3, "blocked": 3, "partial": 4, "empty": 4}.get(status, 0)
    except USPPError as exc:
        diagnostics = [exc.diagnostic.to_dict()]
        if getattr(exc, "stdout", "") or getattr(exc, "stderr", ""):
            data = dict(stdout=exc.stdout, stderr=exc.stderr)
        category = exc.diagnostic.category
        if category == "backend":
            status, code = "backend_failed", 5
        elif category == "cancelled":
            status, code = "cancelled", 130
        elif category in ("unsupported", "missing_resource"):
            status, code = "blocked" if args.command in ("plan", "build", "convert", "plan-export", "export", "plan-edit", "apply-edit", "prepare-capture", "capture-painter") else "unsupported", 3
        else:
            status, code = "failed", 2
    except OSError as exc:
        diagnostics = [dict(code="IO_ERROR", message=exc.strerror or "Filesystem operation failed", severity="error", category="io")]
        status, code = "failed", 2
    except KeyboardInterrupt:
        diagnostics = [dict(code="CANCELLED", message="Operation cancelled", severity="error", category="cancelled")]
        status, code = "cancelled", 130
    envelope = dict(schema_version="1.0", sdk_version=__version__, operation=args.command,
                    status=status, result=data, diagnostics=diagnostics)
    for diagnostic in diagnostics:
        _stderr(f"{diagnostic['code']}: {diagnostic['message']}")
    if args.command in ("plan", "build", "pack", "convert") and isinstance(data, dict):
        for key in ("stdout", "stderr"):
            if data.get(key):
                _stderr(data[key])
    # Spool before stdout so a policy failure cannot leave a truncated JSON result.
    with tempfile.SpooledTemporaryFile(max_size=1024**2) as stream:
        try:
            _write_json(stream, envelope, ArchivePolicy().max_export_bytes, compact=args.json)
        except USPPError as exc:
            code = 2
            print(f"{exc.diagnostic.code}: {exc}", file=sys.stderr)
            stream.seek(0)
            stream.truncate()
            envelope.update(status="failed", result=None, diagnostics=[exc.diagnostic.to_dict()])
            _write_json(stream, envelope, ArchivePolicy().max_export_bytes, compact=args.json)
        stream.seek(0)
        while chunk := stream.read(65536):
            sys.stdout.write(chunk.decode("ascii"))
    return code


def _archive_action(args, decode_options):
    data, status, diagnostics = None, "success", []
    with Archive.open(args.input) as archive:
        if args.command == "inspect-embedded-image":
            from .embedded_resources import inspect_embedded_resources
            from .native_image import decode_embedded_image, decode_image_dataset
            policy = DecodePolicy(max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms)
            if args.dataset is not None:
                image = decode_image_dataset(archive, args.dataset, decode_policy=policy)
            else:
                resource = inspect_embedded_resources(archive, policy=policy).get(args.resource_id)
                image = decode_embedded_image(archive, resource, decode_policy=policy)
            data = image.to_dict(embed_pixels=args.embed_pixels, max_embed_bytes=args.max_embed_bytes)
            status = "inspected"
        elif args.command == "inspect-embedded-resources":
            from .embedded_resources import inspect_embedded_resources, export_embedded_resource_inventory
            options = dict(policy=DecodePolicy(max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms))
            values = dict(include_values=args.include_values, max_embed_bytes=args.max_embed_bytes)
            data = export_embedded_resource_inventory(archive, args.output, **options, **values) if args.output else inspect_embedded_resources(archive, **options).to_dict(**values)
            status, diagnostics = data["status"], data["diagnostics"]
        elif args.command == "extract-embedded-resource":
            from dataclasses import replace
            from .models import ExportPolicy
            from .embedded_resources import inspect_embedded_resources, extract_embedded_resource
            inventory = inspect_embedded_resources(archive, policy=DecodePolicy(max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms))
            policy = replace(ExportPolicy(), max_output_bytes=args.max_output_bytes) if args.max_output_bytes is not None else ExportPolicy()
            data = extract_embedded_resource(archive, inventory.get(args.resource_id), args.output, part=args.part, export_policy=policy)
        elif args.command == "discover-resources":
            from .resource_discovery import discover_resources, export_resource_discovery
            options = dict(dataset_paths=args.dataset_paths, max_candidates=args.max_candidates, cursor=args.cursor,
                policy=DecodePolicy(max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms))
            values = dict(include_values=args.include_values, max_embed_bytes=args.max_embed_bytes)
            data = export_resource_discovery(archive, args.output, **values, **options) if args.output else discover_resources(archive, **options).to_dict(**values)
            status, diagnostics = data["status"], data["diagnostics"]
        elif args.command == "select-values":
            from .selection import export_selection, load_selections, select_values
            selections = load_selections(args.selections)
            options = dict(policy=DecodePolicy(max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms),
                           embed_binary=args.embed_binary, max_embed_bytes=args.max_embed_bytes)
            data = export_selection(archive, selections, args.output, **options) if args.output else select_values(archive, selections, **options)
            status, diagnostics = data["status"], data["diagnostics"]
        elif args.command == "inspect-semantic":
            from .semantic import inspect_semantics
            data = inspect_semantics(archive, dataset_paths=args.dataset_paths, policy=DecodePolicy(
                max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms)).to_dict()
            status, diagnostics = data["status"], data["diagnostics"]
        elif args.command == "inspect":
            data = inspection(archive, **decode_options)
            diagnostics = data["diagnostics"]
            status = data["status"]
        elif args.command == "validate":
            data = archive.validate(verify_payloads=args.verify_payloads, verify_hashes=args.verify_hashes).to_dict()
            diagnostics = data["diagnostics"]
            status = data["status"]
        elif args.command == "export-data":
            data = export_data(archive, args.output, decode_policy=DecodePolicy(
                max_bytes=args.decode_max_bytes, max_milliseconds=args.decode_timeout_ms,
                max_nodes=args.decode_max_nodes, max_items=args.decode_max_items), node_records=args.node_records)
            status, diagnostics = data["status"], data["diagnostics"]
        elif args.command == "export-json":
            data = export_json(archive, args.output, include_source_paths=args.include_source_paths, **decode_options)
            diagnostics = data["diagnostics"]
            status = data["status"]
        elif args.command == "extract-members":
            data = extract_members(archive, args.output, members=args.members)
        elif args.command == "extract-rasters":
            data = extract_rasters(archive, args.output, request_ids=args.request_ids)
            status, diagnostics = data["status"], data["diagnostics"]
    return data, status, diagnostics
