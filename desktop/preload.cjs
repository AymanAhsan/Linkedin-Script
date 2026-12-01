'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('outreach', {
  settings: () => ipcRenderer.invoke('workspace:settings'),
  snapshot: (jobId = null) => ipcRenderer.invoke('workspace:snapshot', jobId),
  pick: kind => ipcRenderer.invoke('workspace:pick', kind),
  openFolder: () => ipcRenderer.invoke('workspace:open-folder'),
  run: (name, options = {}) => ipcRenderer.invoke('command:run', name, options),
  reply: choice => ipcRenderer.invoke('command:reply', choice),
  stop: () => ipcRenderer.invoke('command:stop'),
  activity: () => ipcRenderer.invoke('activity:list'),
  onActivity: handler => { ipcRenderer.on('activity:update', (_event, data) => handler(data)); },
  openLink: url => ipcRenderer.invoke('link:open', url),
  copy: text => ipcRenderer.invoke('text:copy', text),
});
