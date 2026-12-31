const { contextBridge, ipcRenderer } = require("electron");
contextBridge.exposeInMainWorld("ghost", {
  subscribe: (cb) => {
    const f = (_e, v) => cb(v);
    ipcRenderer.on("hr:pointer", f);
    return () => ipcRenderer.removeListener("hr:pointer", f);
  },
});
