/* Independent C consumer for the fixture produced by tests/native/test_native.py. */
#include "uspp.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#include <process.h>
#else
#include <pthread.h>
#endif

#define EXPECTED_BYTES (2ULL*1024*1024+257)
#define CHECK(test) do { if (!(test)) { fprintf(stderr,"C ABI check failed at line %d: %s\n",__LINE__,#test); return 1; } } while(0)

static int contains(uspp_buffer buffer,const char *text) {
    size_t length=strlen(text);
    uint64_t index;
    for (index=0; index+length<=buffer.length; ++index)
        if (!memcmp(buffer.data+index,text,length)) return 1;
    return 0;
}
static int worker(const char *path) {
    uspp_handle archive=0,stream=0;
    uspp_buffer data={0};
    uint64_t offset=0,i;
    if (uspp_open_v1(path,strlen(path),NULL,0,&archive)!=USPP_OK) return 1;
    if (uspp_dataset_open_v1(archive,0,&stream)!=USPP_OK) return 2;
    for (;;) {
        if (uspp_stream_read_v1(archive,stream,65536,&data)!=USPP_OK) return 3;
        if (!data.length) break;
        for (i=0; i<data.length; ++i) if (data.data[i]!=(uint8_t)((offset+i)%256)) return 4;
        offset+=data.length;
        if (uspp_buffer_free_v1(data.owner)!=USPP_OK) return 5;
    }
    if (offset!=EXPECTED_BYTES) return 6;
    if (uspp_stream_close_v1(archive,stream)!=USPP_OK || uspp_close_v1(archive)!=USPP_OK) return 7;
    return 0;
}
struct task { const char *path; int result; };
#ifdef _WIN32
static unsigned __stdcall run_worker(void *value) { struct task *task=(struct task*)value; task->result=worker(task->path); return 0; }
#else
static void *run_worker(void *value) { struct task *task=(struct task*)value; task->result=worker(task->path); return NULL; }
#endif
static int exercise(const char *home,const char *sdk,const char *path) {
    uspp_handle archive=0,other=0,stream=0;
    uspp_buffer data={0},retained={0},pool[4096];
    uint64_t owner;
    size_t i;
    char *missing;
    struct task tasks[6];
#ifdef _WIN32
    HANDLE threads[6];
#else
    pthread_t threads[6];
#endif
    CHECK(uspp_abi_version()==0x00010000);
    CHECK(uspp_manifest_v1(0,&data)==USPP_NOT_INITIALIZED && !data.owner);
    CHECK(uspp_initialize_v1("\xff",1,sdk,strlen(sdk))==USPP_INVALID_ARGUMENT);
    CHECK(uspp_last_error_v1(0,&data)==USPP_OK && contains(data,"FFI_ARGUMENT"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_initialize_v1(home,strlen(home),sdk,strlen(sdk))==USPP_OK);
    CHECK(uspp_initialize_v1(home,strlen(home),sdk,strlen(sdk))==USPP_OK);
    CHECK(uspp_open_v1(NULL,1,NULL,0,&archive)==USPP_INVALID_ARGUMENT && !archive);
    CHECK(uspp_open_v1(path,strlen(path),NULL,0,NULL)==USPP_INVALID_ARGUMENT);
    CHECK(uspp_open_v1(path,strlen(path),"{",1,&archive)==USPP_INVALID_ARGUMENT && !archive);
    CHECK(uspp_open_v1(path,strlen(path),"{\"max_entries\":1}",17,&archive)==USPP_LIMIT && !archive);
    missing=(char*)malloc(strlen(path)+16);
    CHECK(missing!=NULL);
    strcpy(missing,path); strcat(missing,".missing");
    CHECK(uspp_open_v1(missing,strlen(missing),NULL,0,&archive)==USPP_IO_ERROR && !archive);
    free(missing);
    CHECK(uspp_last_error_v1(0,&data)==USPP_OK && contains(data,"IO_ERROR"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_open_v1(path,strlen(path),NULL,0,&archive)==USPP_OK && archive);
    CHECK(uspp_manifest_v1(archive,NULL)==USPP_INVALID_ARGUMENT);
    CHECK(uspp_dataset_open_v1(archive,UINT64_MAX,&stream)==USPP_INVALID_ARGUMENT && !stream);
    CHECK(uspp_last_error_v1(archive,&data)==USPP_OK && contains(data,"index"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_datasets_v1(archive,&data)==USPP_OK && contains(data,"paint/document.bin"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_members_v1(archive,&data)==USPP_OK && contains(data,"unknown/retained.dat"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_member_open_v1(archive,6,&stream)==USPP_OK);
    CHECK(uspp_stream_read_v1(archive,stream,100,&data)==USPP_OK && data.length==16 && !memcmp(data.data,"opaque extension",16));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_stream_close_v1(archive,stream)==USPP_OK);
    CHECK(uspp_validate_v1(archive,3,&data)==USPP_OK && contains(data,"\"valid\": true"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_validate_v1(archive,4,&data)==USPP_INVALID_ARGUMENT && !data.owner);
    for (i=0;i<500;++i) {
        CHECK(uspp_manifest_v1(archive,&data)==USPP_OK);
        owner=data.owner;
        CHECK(uspp_buffer_free_v1(owner)==USPP_OK);
        CHECK(uspp_buffer_free_v1(owner)==USPP_INVALID_HANDLE);
    }
    CHECK(uspp_manifest_v1(archive,&retained)==USPP_OK);
    CHECK(uspp_close_v1(archive)==USPP_OK);
    CHECK(contains(retained,"format_version"));
    CHECK(uspp_buffer_free_v1(retained.owner)==USPP_OK);
    CHECK(uspp_close_v1(archive)==USPP_INVALID_HANDLE);
    CHECK(uspp_open_v1(path,strlen(path),NULL,0,&archive)==USPP_OK);
    CHECK(uspp_dataset_open_v1(archive,0,&stream)==USPP_OK);
    for (i=0;i<4096;++i) CHECK(uspp_manifest_v1(archive,&pool[i])==USPP_OK);
    CHECK(uspp_stream_read_v1(archive,stream,17,&data)==USPP_LIMIT && !data.owner);
    for (i=0;i<4096;++i) CHECK(uspp_buffer_free_v1(pool[i].owner)==USPP_OK);
    CHECK(uspp_stream_read_v1(archive,stream,17,&data)==USPP_OK && data.length==17);
    for (i=0;i<17;++i) CHECK(data.data[i]==i); /* Pool failure did not consume input. */
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_buffer_free_v1(archive)==USPP_INVALID_HANDLE); /* Owner kinds do not alias. */
    CHECK(uspp_open_v1(path,strlen(path),NULL,0,&other)==USPP_OK);
    CHECK(uspp_stream_read_v1(other,stream,17,&data)==USPP_INVALID_HANDLE);
    CHECK(uspp_last_error_v1(other,&data)==USPP_OK && contains(data,"FFI_INVALID_STREAM"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_close_v1(other)==USPP_OK);
    CHECK(uspp_cancel_v1(archive)==USPP_OK);
    CHECK(uspp_manifest_v1(archive,&data)==USPP_CANCELLED && !data.owner);
    CHECK(uspp_stream_close_v1(archive,stream)==USPP_OK); /* Cleanup still works. */
    CHECK(uspp_reset_cancel_v1(archive)==USPP_OK);
    CHECK(uspp_close_v1(archive)==USPP_OK);
    CHECK(uspp_stream_read_v1(archive,stream,17,&data)==USPP_INVALID_HANDLE);
    for (i=0;i<6;++i) {
        tasks[i].path=path; tasks[i].result=-1;
#ifdef _WIN32
        threads[i]=(HANDLE)_beginthreadex(NULL,0,run_worker,&tasks[i],0,NULL);
        CHECK(threads[i]!=NULL);
#else
        CHECK(pthread_create(&threads[i],NULL,run_worker,&tasks[i])==0);
#endif
    }
    for (i=0;i<6;++i) {
#ifdef _WIN32
        CHECK(WaitForSingleObject(threads[i],30000)==WAIT_OBJECT_0); CloseHandle(threads[i]);
#else
        CHECK(pthread_join(threads[i],NULL)==0);
#endif
        CHECK(tasks[i].result==0);
    }
    CHECK(uspp_buffer_free_v1(0)==USPP_OK);
    puts("C ABI smoke passed: binary data, ownership, errors, limits, cancellation, six concurrent handles");
    return 0;
}
static int bad_initialize(const char *home,const char *sdk) {
    uspp_buffer error={0};
    CHECK(uspp_initialize_v1(home,strlen(home),sdk,strlen(sdk))==USPP_RUNTIME_ERROR);
    CHECK(uspp_last_error_v1(0,&error)==USPP_OK && contains(error,"FFI_"));
    CHECK(uspp_buffer_free_v1(error.owner)==USPP_OK);
    CHECK(uspp_manifest_v1(0,&error)==USPP_NOT_INITIALIZED);
    CHECK(uspp_initialize_v1(home,strlen(home),sdk,strlen(sdk))==USPP_RUNTIME_ERROR);
    puts("C ABI failed initialization returned an error without exiting the host");
    return 0;
}
static int retry_initialize(const char *home,const char *bad_sdk,const char *sdk,const char *path) {
    uspp_buffer data={0};
    char *other_home=(char*)malloc(strlen(home)+16);
    CHECK(other_home!=NULL);
    strcpy(other_home,home); strcat(other_home,".different");
    CHECK(uspp_initialize_v1(home,strlen(home),bad_sdk,strlen(bad_sdk))==USPP_RUNTIME_ERROR);
    CHECK(uspp_last_error_v1(0,&data)==USPP_OK && contains(data,"FFI_SDK_"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(uspp_manifest_v1(0,&data)==USPP_NOT_INITIALIZED);
    CHECK(uspp_initialize_v1(other_home,strlen(other_home),sdk,strlen(sdk))==USPP_RUNTIME_ERROR);
    CHECK(uspp_last_error_v1(0,&data)==USPP_OK && contains(data,"FFI_RUNTIME_CONFIG"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    free(other_home);
    CHECK(uspp_initialize_v1(home,strlen(home),bad_sdk,strlen(bad_sdk))==USPP_RUNTIME_ERROR);
    CHECK(uspp_initialize_v1(home,strlen(home),sdk,strlen(sdk))==USPP_OK);
    CHECK(uspp_initialize_v1(home,strlen(home),sdk,strlen(sdk))==USPP_OK);
    CHECK(uspp_initialize_v1(home,strlen(home),bad_sdk,strlen(bad_sdk))==USPP_RUNTIME_ERROR);
    CHECK(uspp_last_error_v1(0,&data)==USPP_OK && contains(data,"FFI_RUNTIME_CONFIG"));
    CHECK(uspp_buffer_free_v1(data.owner)==USPP_OK);
    CHECK(worker(path)==0);
    puts("C ABI initialization retry passed: corrected SDK, pinned runtime, original binary bytes");
    return 0;
}
#ifdef _WIN32
static char *utf8(const wchar_t *value) {
    int length=WideCharToMultiByte(CP_UTF8,WC_ERR_INVALID_CHARS,value,-1,NULL,0,NULL,NULL);
    char *result;
    if (!length) return NULL;
    result=(char*)malloc((size_t)length);
    if (!result || !WideCharToMultiByte(CP_UTF8,WC_ERR_INVALID_CHARS,value,-1,result,length,NULL,NULL)) { free(result); return NULL; }
    return result;
}
int wmain(int argc,wchar_t **argv) {
    char *args[6]={0}; int i,status=2;
    if (argc!=4 && argc!=6) { fputs("usage: uspp_c_smoke [--retry-init] PYTHON_HOME [BAD_SDK] SDK_PATH FIXTURE\n",stderr); return 2; }
    for (i=1;i<argc;++i) { args[i]=utf8(argv[i]); if (!args[i]) goto cleanup; }
    if (argc==6 && !strcmp(args[1],"--retry-init")) status=retry_initialize(args[2],args[3],args[4],args[5]);
    else if (argc==4) status=!strcmp(args[1],"--bad-init") ? bad_initialize(args[2],args[3]) : exercise(args[1],args[2],args[3]);
cleanup:
    for (i=1;i<argc;++i) free(args[i]);
    return status;
}
#else
int main(int argc,char **argv) {
    if (argc==6 && !strcmp(argv[1],"--retry-init")) return retry_initialize(argv[2],argv[3],argv[4],argv[5]);
    if (argc!=4) { fputs("usage: uspp_c_smoke PYTHON_HOME SDK_PATH FIXTURE\n",stderr); return 2; }
    return !strcmp(argv[1],"--bad-init") ? bad_initialize(argv[2],argv[3]) : exercise(argv[1],argv[2],argv[3]);
}
#endif
