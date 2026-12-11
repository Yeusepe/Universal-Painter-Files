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
         uint32_t uspp_abi_version(void);
         uspp_status uspp_initialize_v1(const char *python_home, uint64_t home_length, const char *sdk_path, uint64_t sdk_length);
         uspp_status uspp_open_v1(const char *path, uint64_t path_length, const char *policy_json, uint64_t policy_length, uspp_handle *out_archive);
         uspp_status uspp_project_open_v1(const char *path, uint64_t path_length, const char *policy_json, uint64_t policy_length, uspp_handle *out_project);
         uspp_status uspp_project_open_spp_v1(const char *path, uint64_t path_length, const char *options_json, uint64_t options_length, uspp_handle *out_project);
         uspp_status uspp_project_info_v1(uspp_handle project, uspp_buffer *out_cbor);
         uspp_status uspp_project_nodes_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_get_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_view_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_related_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_array_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_samples_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_assets_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_asset_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_buffer *out_cbor);
         uspp_status uspp_project_image_open_v1(uspp_handle project, const uint8_t *request, uint64_t length, uspp_handle *out_stream);
         uspp_status uspp_project_image_info_v1(uspp_handle project, uspp_handle stream, uspp_buffer *out_cbor);
         uspp_status uspp_project_asset_export_v1(uspp_handle project, const uint8_t *request, uint64_t length);
         uspp_status uspp_project_set_v1(uspp_handle project, const uint8_t *request, uint64_t length);
         uspp_status uspp_project_save_v1(uspp_handle project, const char *path, uint64_t length);
         uspp_status uspp_close_v1(uspp_handle archive);
         uspp_status uspp_manifest_v1(uspp_handle archive, uspp_buffer *out_json);
         uspp_status uspp_datasets_v1(uspp_handle archive, uspp_buffer *out_json);
         uspp_status uspp_members_v1(uspp_handle archive, uspp_buffer *out_json);
         uspp_status uspp_validate_v1(uspp_handle archive, uint32_t flags, uspp_buffer *out_json);
         uspp_status uspp_dataset_open_v1(uspp_handle archive, uint64_t index, uspp_handle *out_stream);
         uspp_status uspp_member_open_v1(uspp_handle archive, uint64_t index, uspp_handle *out_stream);
         uspp_status uspp_stream_read_v1(uspp_handle archive, uspp_handle stream, uint64_t max_bytes, uspp_buffer *out_bytes);
         uspp_status uspp_stream_close_v1(uspp_handle archive, uspp_handle stream);
         uspp_status uspp_cancel_v1(uspp_handle archive);
         uspp_status uspp_reset_cancel_v1(uspp_handle archive);
         uspp_status uspp_last_error_v1(uspp_handle archive_or_zero, uspp_buffer *out_json);
         uspp_status uspp_buffer_free_v1(uint64_t owner);
