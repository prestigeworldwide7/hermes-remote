// A liveness observation of our own single-threaded helper, not an input monitor.
// Never inspect task memory, event payloads, the desktop or unrelated processes.
#include <node_api.h>
#include <libproc.h>
#include <sys/proc_info.h>
#include <unistd.h>
static napi_value progress(napi_env env,napi_callback_info info){
  size_t n=1; napi_value arg,result;int32_t pid;struct proc_taskinfo ti;struct proc_bsdinfo bi;
  if(napi_get_cb_info(env,info,&n,&arg,NULL,NULL)!=napi_ok||n!=1||napi_get_value_int32(env,arg,&pid)!=napi_ok||pid<=0||proc_pidinfo(pid,PROC_PIDTBSDINFO,0,&bi,sizeof(bi))!=sizeof(bi)||bi.pbi_ppid!=(uint32_t)getpid()||proc_pidinfo(pid,PROC_PIDTASKINFO,0,&ti,sizeof(ti))!=sizeof(ti)){
    napi_throw_error(env,NULL,"Monitor progress unavailable");return NULL;
  }
  napi_create_uint32(env,(uint32_t)ti.pti_syscalls_unix,&result);return result;
}
napi_value hiddenClickThroughCount(napi_env env,napi_callback_info info);
NAPI_MODULE_INIT(){napi_value fn;napi_create_function(env,"hiddenClickThroughCount",NAPI_AUTO_LENGTH,hiddenClickThroughCount,NULL,&fn);napi_set_named_property(env,exports,"hiddenClickThroughCount",fn);napi_create_function(env,"progress",NAPI_AUTO_LENGTH,progress,NULL,&fn);napi_set_named_property(env,exports,"progress",fn);return exports;}
