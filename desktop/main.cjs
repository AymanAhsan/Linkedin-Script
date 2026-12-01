'use strict';

const { app, BrowserWindow, clipboard, dialog, ipcMain, shell } = require('electron');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { fileURLToPath } = require('node:url');
const { commandArguments, verifiedUrl } = require('./commands.cjs');

const page = path.join(__dirname, 'index.html');
const snapshotScript = fs.readFileSync(path.join(__dirname, 'snapshot.py'), 'utf8');
const defaultPython = process.platform === 'win32' ? 'python' : 'python3';
const maxOutput = 240000;
const environment = { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUNBUFFERED: '1' };
delete environment.PYTHONPATH;

if (process.env.OUTREACH_DESK_USER_DATA) {
  app.setPath('userData', path.resolve(process.env.OUTREACH_DESK_USER_DATA));
}

let window;
let settings;
let active;
let activity = [];
let runSequence = 0;

function workspaceExists(folder) {
  try {
    return path.isAbsolute(folder) && fs.statSync(path.join(folder, 'cli.py')).isFile()
      && fs.statSync(path.join(folder, 'jobs', 'commands.py')).isFile();
  } catch {
    return false;
  }
}

function settingsFile() {
  return path.join(app.getPath('userData'), 'workspace.json');
}

function loadSettings() {
  const workspace = process.env.OUTREACH_DESK_WORKSPACE || path.resolve(__dirname, '..');
  const defaults = { workspace: workspaceExists(workspace) ? workspace : '', python: defaultPython };
  try {
    const saved = JSON.parse(fs.readFileSync(settingsFile(), 'utf8'));
    return { ...defaults, ...saved };
  } catch {
    return defaults;
  }
}

function saveSettings(updated) {
  const file = settingsFile();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(updated), 'utf8');
  settings = updated;
  activity = [];
  sendActivity();
  return settings;
}

function launchPython(args) {
  if (!workspaceExists(settings.workspace)) {
    throw new Error('Choose the folder containing cli.py and the jobs module in Settings.');
  }
  return spawn(settings.python, ['-u', ...args], {
    cwd: settings.workspace, env: environment, shell: false, windowsHide: true,
  });
}

function readSnapshot(jobId) {
  if (jobId !== null && (!Number.isSafeInteger(jobId) || jobId < 1)) {
    throw new Error('Invalid job ID.');
  }
  const args = ['-c', snapshotScript, settings.workspace];
  if (jobId !== null) args.push('--job', String(jobId));
  const child = launchPython(args);
  child.stdin.end();
  return new Promise((resolve, reject) => {
    let output = '';
    let error = '';
    const timer = setTimeout(() => child.kill(), 20000);
    child.stdout.setEncoding('utf8').on('data', chunk => { output += chunk; });
    child.stderr.setEncoding('utf8').on('data', chunk => { error = (error + chunk).slice(-maxOutput); });
    child.once('error', cause => reject(new Error(`Could not start Python. Check Settings. ${cause.message}`)));
    child.once('close', code => {
      clearTimeout(timer);
      if (code !== 0) {
        reject(new Error(error.trim() || 'Could not read the workspace database.'));
        return;
      }
      try {
        resolve(JSON.parse(output));
      } catch {
        reject(new Error('Python returned an unreadable workspace snapshot.'));
      }
    });
  });
}

function sendActivity() {
  if (window && !window.isDestroyed()) {
    window.webContents.send('activity:update', activity);
  }
}

function updatePrompt(record) {
  if (record.answered) return;
  if (record.command === 'login' && record.output.includes("Press Enter here once you're signed in")) {
    record.prompt = 'login';
  } else if (record.command === 'search' && record.output.includes('Would you like to continue the sequence? (y/n)')) {
    record.prompt = 'search';
  }
}

function runCommand(name, parameters) {
  if (active) throw new Error('A command is already running.');
  const args = commandArguments(name, parameters);
  const child = launchPython(['cli.py', ...args]);
  const record = {
    id: ++runSequence, command: name, status: 'running', at: new Date().toISOString(),
    output: '', prompt: null, answered: false, stopRequested: false,
    jobId: name === 'connect-for-job' ? Number(parameters.jobId) : null,
    send: args.includes('--send'),
  };
  active = { child, record };
  activity = [record, ...activity].slice(0, 18);
  child.stdin.on('error', () => {});
  const append = chunk => {
    record.output = (record.output + chunk).slice(-maxOutput);
    updatePrompt(record);
    sendActivity();
  };
  child.stdout.setEncoding('utf8').on('data', append);
  child.stderr.setEncoding('utf8').on('data', append);
  child.once('error', cause => {
    append(`Could not launch Python. Check Settings. ${cause.message}\n`);
  });
  child.once('close', code => {
    record.status = record.stopRequested ? 'stopped' : code === 0 ? 'completed' : 'failed';
    record.code = code;
    record.prompt = null;
    active = null;
    sendActivity();
  });
  sendActivity();
  return record.id;
}

function answerPrompt(value) {
  const prompt = active?.record?.prompt;
  const allowed = { login: [''], search: ['y', 'n'] };
  if (!prompt || !allowed[prompt].includes(value)) throw new Error('No matching prompt is waiting.');
  active.child.stdin.write(`${value}\n`);
  active.record.answered = true;
  active.record.prompt = null;
  sendActivity();
}

function stopProcess() {
  if (!active || active.record.stopRequested) return;
  const { child, record } = active;
  record.stopRequested = true;
  if (child.pid && process.platform === 'win32') {
    const tool = path.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'taskkill.exe');
    const stopper = spawn(tool, ['/PID', String(child.pid), '/T', '/F'], {
      shell: false, stdio: 'ignore', windowsHide: true,
    });
    stopper.on('error', () => child.kill());
    stopper.on('close', code => {
      if (code !== 0 && active?.child === child) child.kill();
    });
  } else {
    child.kill('SIGINT');
  }
  sendActivity();
}

function trusted(handler) {
  return (event, ...args) => {
    const frame = event.senderFrame;
    if (event.sender !== window?.webContents || !frame || frame.parent || !frame.url.startsWith('file:')
      || fileURLToPath(frame.url) !== page) throw new Error('Untrusted application window.');
    return handler(...args);
  };
}

ipcMain.handle('workspace:settings', trusted(() => settings));
ipcMain.handle('workspace:snapshot', trusted(jobId => readSnapshot(jobId)));
ipcMain.handle('workspace:pick', trusted(async kind => {
  if (active) throw new Error('Wait for the running command to finish before changing Settings.');
  if (!['workspace', 'python'].includes(kind)) throw new Error('Unknown setting.');
  const result = await dialog.showOpenDialog(window, {
    title: kind === 'workspace' ? 'Choose the outreach checkout' : 'Choose the Python interpreter',
    properties: [kind === 'workspace' ? 'openDirectory' : 'openFile'],
    ...(kind === 'python' && process.platform === 'win32' ? { filters: [{ name: 'Python executable', extensions: ['exe'] }] } : {}),
  });
  if (result.canceled) return settings;
  if (active) throw new Error('Wait for the running command to finish before changing Settings.');
  const selected = result.filePaths[0];
  if (kind === 'workspace' && !workspaceExists(selected)) {
    throw new Error('Choose the folder that contains cli.py and jobs/commands.py.');
  }
  if (kind === 'python' && !/^python[\d.]*?(?:\.exe)?$/i.test(path.basename(selected))) {
    throw new Error('Choose a Python executable such as python.exe or python3.');
  }
  return saveSettings({ ...settings, [kind]: selected });
}));
ipcMain.handle('workspace:open-folder', trusted(() => {
  if (!workspaceExists(settings.workspace)) throw new Error('Choose an outreach checkout in Settings.');
  return shell.openPath(settings.workspace);
}));
ipcMain.handle('command:run', trusted(runCommand));
ipcMain.handle('command:reply', trusted(answerPrompt));
ipcMain.handle('command:stop', trusted(stopProcess));
ipcMain.handle('activity:list', trusted(() => activity));
ipcMain.handle('link:open', trusted(value => shell.openExternal(verifiedUrl(value))));
ipcMain.handle('text:copy', trusted(value => {
  if (typeof value !== 'string' || value.length > 100000) throw new Error('Text could not be copied.');
  clipboard.writeText(value);
}));

function createWindow() {
  window = new BrowserWindow({
    title: 'Outreach Desk', width: 1264, height: 860, minWidth: 720, minHeight: 540,
    show: false, autoHideMenuBar: true, backgroundColor: '#faf9f5',
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true, sandbox: true, nodeIntegration: false,
    },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  window.webContents.on('will-navigate', event => event.preventDefault());
  window.once('ready-to-show', () => window.show());
  window.loadFile(page);
}
app.whenReady().then(() => {
  settings = loadSettings();
  createWindow();
  app.on('activate', () => { if (!BrowserWindow.getAllWindows().length) createWindow(); });
});
app.on('before-quit', stopProcess);
app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit(); });
