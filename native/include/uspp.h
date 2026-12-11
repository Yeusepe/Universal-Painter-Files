#ifndef USPP_ABI_V1_H
#define USPP_ABI_V1_H
#if defined(USPP_FFI)
# define USPP_API
# define USPP_CALL
#else
#include <stdint.h>
#if defined(_WIN32)
# ifdef USPP_BUILD
#  define USPP_API __declspec(dllexport)
# else
#  define USPP_API __declspec(dllimport)
# endif
# define USPP_CALL __cdecl
#else
# define USPP_API __attribute__((visibility("default")))
# define USPP_CALL
#endif
#endif
#ifdef __cplusplus
extern "C" {
#endif
typedef uint64_t uspp_handle;
typedef int32_t uspp_status;
enum {
    USPP_OK=0, USPP_INVALID_ARGUMENT=1, USPP_INVALID_HANDLE=2,
    USPP_INVALID_DATA=3, USPP_IO_ERROR=4, USPP_UNSUPPORTED=5,
    USPP_LIMIT=6, USPP_CANCELLED=7, USPP_INTERNAL=8,
    USPP_NOT_INITIALIZED=9, USPP_RUNTIME_ERROR=10
};
typedef struct uspp_buffer {
    const uint8_t *data;
    uint64_t length;
    uint64_t owner;
} uspp_buffer;
/* Character spans are UTF-8 bytes of the stated length, not NUL-terminated.
 * Project request byte spans are CBOR, not text.
 * Output pointers must be writable. Caller memory stays caller-owned.
 * A returned buffer is library-owned until uspp_buffer_free_v1(owner). Do not
 * mutate/free its data pointer. Synchronize access against freeing that buffer.
 * Runtime/library lifetime is the process lifetime; there is no Py_Finalize.
 */
USPP_API uint32_t USPP_CALL uspp_abi_version(void);
/* Failed SDK setup may retry with the same Python home until ready. Python
 * startup failure requires a new process; successful configuration is fixed. */
USPP_API uspp_status USPP_CALL uspp_initialize_v1(const char *python_home, uint64_t home_length, const char *sdk_path, uint64_t sdk_length);
USPP_API uspp_status USPP_CALL uspp_open_v1(const char *path, uint64_t path_length, const char *policy_json, uint64_t policy_length, uspp_handle *out_archive);
/* Project handles also support the raw archive operations below. Project reads
 * take a CBOR request map and return CBOR using the same owned-buffer lifetime.
 * Nodes are paged by last returned node ID: retrying a page does not consume it.
 * These additive entry points retain ABI 1's owned-interpreter contract. */
USPP_API uspp_status USPP_CALL uspp_project_open_v1(const char *path, uint64_t path_length, const char *policy_json, uint64_t policy_length, uspp_handle *out_project);
/* SPP options JSON configures the trusted external source reader: engine,
 * python_executable, optional archive_policy and backend_policy objects.
 * Uses the same project engine after packing; requires backend dependencies. */
USPP_API uspp_status USPP_CALL uspp_project_open_spp_v1(const char *path, uint64_t path_length, const char *options_json, uint64_t options_length, uspp_handle *out_project);
USPP_API uspp_status USPP_CALL uspp_project_info_v1(uspp_handle project, uspp_buffer *out_cbor);
USPP_API uspp_status USPP_CALL uspp_project_nodes_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
USPP_API uspp_status USPP_CALL uspp_project_get_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
/* Normalized source facts/relations reuse node/array references and CBOR values. */
USPP_API uspp_status USPP_CALL uspp_project_view_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
USPP_API uspp_status USPP_CALL uspp_project_related_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
USPP_API uspp_status USPP_CALL uspp_project_array_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
USPP_API uspp_status USPP_CALL uspp_project_samples_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
/* Asset metadata/requests use CBOR. Image samples use the existing stream read/
 * close API; project closure also releases the file-backed decoded stream. */
USPP_API uspp_status USPP_CALL uspp_project_assets_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
USPP_API uspp_status USPP_CALL uspp_project_asset_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
USPP_API uspp_status USPP_CALL uspp_project_image_open_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_handle *out_stream);
USPP_API uspp_status USPP_CALL uspp_project_image_info_v1(uspp_handle project, uspp_handle stream, uspp_buffer *out_cbor);
/* Export writes a caller-selected file (raw/png/pixels) or new mesh directory. */
USPP_API uspp_status USPP_CALL uspp_project_asset_export_v1(uspp_handle project, const uint8_t *request, uint64_t length);
/* Mutations return status only: no response-buffer allocation can fail after a
 * successful edit/save. Saving never overwrites an existing output. */
USPP_API uspp_status USPP_CALL uspp_project_set_v1(uspp_handle project, const uint8_t *request, uint64_t length);
USPP_API uspp_status USPP_CALL uspp_project_save_v1(uspp_handle project, const char *path, uint64_t length);
USPP_API uspp_status USPP_CALL uspp_close_v1(uspp_handle archive);
USPP_API uspp_status USPP_CALL uspp_manifest_v1(uspp_handle archive, uspp_buffer *out_json);
USPP_API uspp_status USPP_CALL uspp_datasets_v1(uspp_handle archive, uspp_buffer *out_json);
USPP_API uspp_status USPP_CALL uspp_members_v1(uspp_handle archive, uspp_buffer *out_json);
/* Flags: 1=payload CRC, 2=declared raster hashes. Invalid reports are still an
 * OK operation; inspect the report's status. Unsupported bits are rejected. */
USPP_API uspp_status USPP_CALL uspp_validate_v1(uspp_handle archive, uint32_t flags, uspp_buffer *out_json);
USPP_API uspp_status USPP_CALL uspp_dataset_open_v1(uspp_handle archive, uint64_t index, uspp_handle *out_stream);
USPP_API uspp_status USPP_CALL uspp_member_open_v1(uspp_handle archive, uint64_t index, uspp_handle *out_stream);
USPP_API uspp_status USPP_CALL uspp_stream_read_v1(uspp_handle archive, uspp_handle stream, uint64_t max_bytes, uspp_buffer *out_bytes);
USPP_API uspp_status USPP_CALL uspp_stream_close_v1(uspp_handle archive, uspp_handle stream);
USPP_API uspp_status USPP_CALL uspp_cancel_v1(uspp_handle archive);
USPP_API uspp_status USPP_CALL uspp_reset_cancel_v1(uspp_handle archive);
/* Archive errors are per handle. Handle 0 returns this C thread's latest
 * boundary/initialization error. Reading an error does not clear it. */
USPP_API uspp_status USPP_CALL uspp_last_error_v1(uspp_handle archive_or_zero, uspp_buffer *out_json);
/* Buffers survive archive closure. Freeing owner 0 is an idempotent no-op;
 * a second free of any other owner is INVALID_HANDLE. */
USPP_API uspp_status USPP_CALL uspp_buffer_free_v1(uint64_t owner);
#ifdef __cplusplus
}
#endif
#endif
