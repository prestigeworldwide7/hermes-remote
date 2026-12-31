const { contextBridge, ipcRenderer } = require("electron");
contextBridge.exposeInMainWorld("hr", {
  initial: () => ipcRenderer.invoke("hr:initial"),
  subscribe: (cb) => {
    const f = (_e, v) => cb(v);
    ipcRenderer.on("hr:state", f);
    return () => ipcRenderer.removeListener("hr:state", f);
  },
  command: (q) => ipcRenderer.invoke("hr:command", q),
  resize: (h) => ipcRenderer.send("hr:size", h),
});
