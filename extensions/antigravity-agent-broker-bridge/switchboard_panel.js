'use strict';

const cp = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const vscode = require('vscode');
const { buildSwitchboardInvocation, resolveBrokerCommand } = require('./broker_command');

const ATLAS_LIST_TIMEOUT_MS = 15000;
const ATLAS_REFRESH_TIMEOUT_MS = 180000;
const MAX_STDERR_CHARS = 16384;
const DASHBOARD_POLL_MS = 500;
const DASHBOARD_LAUNCH_TIMEOUT_MS = 45000;
const DASHBOARD_CLOCK_SKEW_SEC = 2;

let cachedAtlases = null;
let cachedAtlasError = null;
let atlasesLoaded = false;
let atlasLoadPromise = null;
let treeProvider = null;
let dashboardLaunch = null;

function parseAtlasList(stdout) {
  if (typeof stdout !== 'string' || !stdout.trim()) {
    throw new Error('Empty atlas list output.');
  }
  const parsed = JSON.parse(stdout);
  if (!Array.isArray(parsed)) {
    throw new Error('Atlas list output must be a JSON array.');
  }
  return parsed
    .filter(item => item && typeof item === 'object' && (item.id || item.name))
    .map(item => ({
      id: String(item.id || item.name),
      name: String(item.name || item.id),
      root: typeof item.root === 'string' ? item.root : '',
      html_path: typeof item.html_path === 'string' ? item.html_path : '',
      exists: Boolean(item.exists),
      updated_at: item.updated_at !== undefined ? item.updated_at : null,
    }));
}

// The dashboard refuses to run without a real console (its owner-only check).
// cmd's `start` gives it its own console window, exactly as if the owner had
// typed `agent-switchboard dashboard` in a terminal; the dashboard then opens
// the browser itself.
function buildConsoleLaunch(invocation, comspec) {
  const quote = value => `"${String(value).replace(/"/g, '')}"`;
  const line = ['start', quote('Switchboard settings'), quote(invocation.command), ...invocation.args.map(quote)].join(' ');
  return { command: comspec || 'cmd.exe', args: ['/d', '/s', '/c', `"${line}"`] };
}

function brokerHome(env, homeDir) {
  return (env && env.AGENT_BROKER_HOME) || path.join(homeDir, '.agent-broker');
}

// Atlas paths come from the local registry; only open published .html files
// that really live inside the Switchboard home.
function atlasFileAllowed(htmlPath, homePath) {
  try {
    const real = fs.realpathSync(htmlPath);
    const root = fs.realpathSync(homePath);
    const rel = path.relative(root, real);
    return Boolean(rel) && !rel.startsWith('..') && !path.isAbsolute(rel)
      && real.toLowerCase().endsWith('.html') && fs.statSync(real).isFile();
  } catch {
    return false;
  }
}

function lastStderrLines(stderr, maxLines = 8) {
  if (typeof stderr !== 'string' || !stderr.trim()) {
    return '';
  }
  const lines = stderr.split(/\r?\n/).filter(line => line.trim().length > 0);
  return lines.slice(-maxLines).join('\n').slice(-1000);
}

function resolveSwitchboard() {
  const cfg = vscode.workspace.getConfiguration('agentBrokerBridge');
  return resolveBrokerCommand({
    brokerPath: cfg.get('brokerPath', '') || '',
    pythonPath: cfg.get('pythonPath', 'python'),
    homeDir: os.homedir(),
  });
}

function extractAtlasId(target) {
  if (typeof target === 'string') {
    return target;
  }
  if (target && typeof target === 'object') {
    if (typeof target.atlasId === 'string') {
      return target.atlasId;
    }
    if (typeof target.id === 'string') {
      return target.id;
    }
  }
  return '';
}

function runSwitchboardCli(args, timeoutMs) {
  const resolution = resolveSwitchboard();
  if (!resolution.ok) {
    return Promise.reject(new Error(resolution.error));
  }
  const invocation = buildSwitchboardInvocation(resolution, args);
  return new Promise((resolve, reject) => {
    const child = cp.spawn(invocation.command, invocation.args, {
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
      cwd: os.homedir(),
    });
    let stdout = '';
    let stderr = '';
    let settled = false;
    const finish = (err, value) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      if (err) {
        reject(err);
      } else {
        resolve(value);
      }
    };
    const timer = setTimeout(() => {
      try {
        child.kill();
      } catch {
        // already gone
      }
      finish(new Error(`Timed out: ${args.join(' ')}\n${lastStderrLines(stderr)}`.trim()));
    }, timeoutMs);
    child.stdout.on('data', chunk => {
      stdout += chunk.toString('utf8');
    });
    child.stderr.on('data', chunk => {
      stderr = (stderr + chunk.toString('utf8')).slice(-MAX_STDERR_CHARS);
    });
    child.on('error', err => finish(new Error(`Failed to run Switchboard: ${err.message || err}`)));
    child.on('close', code => {
      if (code !== 0) {
        finish(new Error(`Switchboard exited with code ${code}\n${lastStderrLines(stderr)}`.trim()));
      } else {
        finish(null, stdout);
      }
    });
  });
}

async function loadAtlases() {
  if (atlasLoadPromise) {
    return atlasLoadPromise;
  }
  atlasLoadPromise = (async () => {
    try {
      cachedAtlases = parseAtlasList(await runSwitchboardCli(['atlas', 'list', '--json'], ATLAS_LIST_TIMEOUT_MS));
      cachedAtlasError = null;
    } catch (err) {
      cachedAtlases = null;
      cachedAtlasError = err && err.message ? err.message : String(err);
    } finally {
      atlasesLoaded = true;
      atlasLoadPromise = null;
    }
    return cachedAtlases;
  })();
  return atlasLoadPromise;
}

class SwitchboardTreeProvider {
  constructor() {
    this._onDidChangeTreeData = new vscode.EventEmitter();
    this.onDidChangeTreeData = this._onDidChangeTreeData.event;
  }

  refresh() {
    this._onDidChangeTreeData.fire();
  }

  getTreeItem(element) {
    return element;
  }

  async getChildren(element) {
    if (!element) {
      if (!atlasesLoaded) {
        await loadAtlases();
      }
      const dashboardItem = new vscode.TreeItem('Settings dashboard', vscode.TreeItemCollapsibleState.None);
      dashboardItem.iconPath = new vscode.ThemeIcon('settings-gear');
      dashboardItem.description = 'opens in browser';
      dashboardItem.command = { command: 'switchboard.openDashboard', title: 'Open settings dashboard' };

      if (cachedAtlasError !== null) {
        const missingItem = new vscode.TreeItem('Atlases need Switchboard 1.0.85 or newer', vscode.TreeItemCollapsibleState.None);
        missingItem.tooltip = cachedAtlasError;
        missingItem.iconPath = new vscode.ThemeIcon('warning');
        return [dashboardItem, missingItem];
      }
      const atlasesItem = new vscode.TreeItem('Atlases', vscode.TreeItemCollapsibleState.Expanded);
      atlasesItem.iconPath = new vscode.ThemeIcon('book');
      atlasesItem._isAtlasesGroup = true;
      return [dashboardItem, atlasesItem];
    }
    if (element._isAtlasesGroup) {
      return (cachedAtlases || []).map(atlas => {
        const item = new vscode.TreeItem(atlas.name || atlas.id, vscode.TreeItemCollapsibleState.None);
        item.description = atlas.exists ? undefined : 'not built';
        item.tooltip = atlas.html_path || atlas.id;
        item.contextValue = 'switchboardAtlas';
        item.iconPath = new vscode.ThemeIcon(atlas.exists ? 'file-code' : 'circle-outline');
        item.atlasId = atlas.id;
        item.command = { command: 'switchboard.openAtlas', title: 'Open atlas', arguments: [atlas.id] };
        return item;
      });
    }
    return [];
  }
}

async function refreshView() {
  atlasesLoaded = false;
  await loadAtlases();
  if (treeProvider) {
    treeProvider.refresh();
  }
}

function clearDashboardLaunch() {
  if (!dashboardLaunch) {
    return;
  }
  const current = dashboardLaunch;
  dashboardLaunch = null;
  if (current.pollTimer) {
    clearInterval(current.pollTimer);
  }
  if (current.timeoutTimer) {
    clearTimeout(current.timeoutTimer);
  }
  if (current.statusBar && typeof current.statusBar.dispose === 'function') {
    try {
      current.statusBar.dispose();
    } catch {
      // already disposed
    }
  }
}

function readDashboardReady(readyPath) {
  try {
    const raw = fs.readFileSync(readyPath, 'utf8');
    const parsed = JSON.parse(raw);
    if (
      parsed &&
      typeof parsed === 'object' &&
      typeof parsed.started_at === 'number' &&
      Number.isFinite(parsed.started_at)
    ) {
      return parsed;
    }
  } catch {
    // not ready yet or unreadable
  }
  return null;
}

function openDashboard() {
  if (dashboardLaunch) {
    vscode.window.showInformationMessage('Switchboard settings are opening...');
    return;
  }
  const resolution = resolveSwitchboard();
  if (!resolution.ok) {
    vscode.window.showErrorMessage(`Switchboard not found: ${resolution.error}`);
    return;
  }
  const homePath = brokerHome(process.env, os.homedir());
  const readyPath = path.join(homePath, 'dashboard-ready.json');
  const logPath = path.join(homePath, 'dashboard-launch.log');
  const clickTimeSec = Date.now() / 1000;
  const invocation = buildSwitchboardInvocation(resolution, ['dashboard', '--hidden']);
  let child;
  try {
    child = cp.spawn(invocation.command, invocation.args, {
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
      cwd: os.homedir(),
    });
  } catch (err) {
    vscode.window.showErrorMessage(`Could not start the settings dashboard: ${err.message || err}`);
    return;
  }

  const statusBar = vscode.window.setStatusBarMessage('$(sync~spin) Opening Switchboard settings...');
  const launch = {
    clickTimeSec,
    readyPath,
    logPath,
    statusBar,
    pollTimer: null,
    timeoutTimer: null,
  };
  dashboardLaunch = launch;

  const isReady = () => {
    const marker = readDashboardReady(launch.readyPath);
    return Boolean(marker && marker.started_at >= launch.clickTimeSec - DASHBOARD_CLOCK_SKEW_SEC);
  };

  const checkReady = () => {
    if (dashboardLaunch !== launch) {
      return;
    }
    if (isReady()) {
      clearDashboardLaunch();
    }
  };

  const onTimeout = () => {
    if (dashboardLaunch !== launch) {
      return;
    }
    const ready = isReady();
    clearDashboardLaunch();
    if (ready) {
      return;
    }
    Promise.resolve(
      vscode.window.showWarningMessage(
        `Switchboard settings did not open. Log: ${launch.logPath}`,
        'Try again'
      )
    ).then(choice => {
      if (choice === 'Try again') {
        openDashboard();
      }
    }, () => {});
  };

  launch.pollTimer = setInterval(checkReady, DASHBOARD_POLL_MS);
  if (launch.pollTimer && typeof launch.pollTimer.unref === 'function') {
    launch.pollTimer.unref();
  }
  launch.timeoutTimer = setTimeout(onTimeout, DASHBOARD_LAUNCH_TIMEOUT_MS);
  if (launch.timeoutTimer && typeof launch.timeoutTimer.unref === 'function') {
    launch.timeoutTimer.unref();
  }

  child.on('error', err => {
    if (dashboardLaunch === launch) {
      clearDashboardLaunch();
    }
    vscode.window.showErrorMessage(`Could not start the settings dashboard: ${err.message || err}`);
  });
  child.unref();
}

async function findAtlas(atlasId) {
  if (!atlasesLoaded) {
    await loadAtlases();
  }
  let entry = (cachedAtlases || []).find(item => item.id === atlasId);
  if (!entry) {
    await refreshView();
    entry = (cachedAtlases || []).find(item => item.id === atlasId);
  }
  return entry;
}

async function openAtlas(target, afterRefresh = false) {
  const atlasId = extractAtlasId(target);
  if (!atlasId) {
    return;
  }
  const entry = await findAtlas(atlasId);
  if (cachedAtlasError !== null) {
    vscode.window.showErrorMessage(cachedAtlasError);
    return;
  }
  if (!entry) {
    vscode.window.showErrorMessage(`Atlas not found: ${atlasId}`);
    return;
  }
  const label = entry.name || entry.id;
  if (!entry.exists) {
    if (afterRefresh) {
      vscode.window.showErrorMessage(`Atlas "${label}" is still not built.`);
      return;
    }
    const picked = await vscode.window.showInformationMessage(`Atlas "${label}" has not been built yet.`, 'Build it now');
    if (picked && await refreshAtlas(entry.id)) {
      await openAtlas(entry.id, true);
    }
    return;
  }
  if (!atlasFileAllowed(entry.html_path, brokerHome(process.env, os.homedir()))) {
    vscode.window.showErrorMessage(`Atlas "${label}" points outside the Switchboard folder; not opening it.`);
    return;
  }
  await vscode.env.openExternal(vscode.Uri.file(fs.realpathSync(entry.html_path)));
}

async function refreshAtlas(target) {
  const atlasId = extractAtlasId(target);
  if (!atlasId) {
    return false;
  }
  try {
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title: `Refreshing atlas: ${atlasId}`, cancellable: false },
      () => runSwitchboardCli(['atlas', 'refresh', atlasId], ATLAS_REFRESH_TIMEOUT_MS)
    );
  } catch (err) {
    vscode.window.showErrorMessage(`Failed to refresh atlas ${atlasId}: ${err.message || err}`);
    return false;
  }
  await refreshView();
  return true;
}

async function showMenu() {
  await refreshView();
  const items = [{ label: '$(settings-gear) Settings dashboard', description: 'opens in browser', action: 'dashboard' }];
  if (cachedAtlasError !== null) {
    items.push({ label: '$(warning) Atlases need Switchboard 1.0.85 or newer', detail: lastStderrLines(cachedAtlasError, 2), action: 'none' });
  } else {
    for (const atlas of cachedAtlases || []) {
      items.push({
        label: `$(book) ${atlas.name || atlas.id}`,
        description: atlas.exists ? 'atlas' : 'atlas, not built',
        action: 'atlas',
        atlasId: atlas.id,
      });
    }
  }
  const picked = await vscode.window.showQuickPick(items, { placeHolder: 'Switchboard settings and atlases' });
  if (!picked) {
    return;
  }
  if (picked.action === 'dashboard') {
    openDashboard();
  } else if (picked.action === 'atlas') {
    await openAtlas(picked.atlasId);
  }
}

function activate(context) {
  treeProvider = new SwitchboardTreeProvider();
  const treeView = vscode.window.createTreeView('switchboard.home', { treeDataProvider: treeProvider });

  const statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  statusBarItem.text = '$(settings-gear) Switchboard';
  statusBarItem.tooltip = 'Switchboard settings and atlases';
  statusBarItem.command = 'switchboard.showMenu';
  statusBarItem.show();

  context.subscriptions.push(
    treeView,
    statusBarItem,
    vscode.commands.registerCommand('switchboard.showMenu', showMenu),
    vscode.commands.registerCommand('switchboard.openDashboard', openDashboard),
    vscode.commands.registerCommand('switchboard.openAtlas', target => openAtlas(target)),
    vscode.commands.registerCommand('switchboard.refreshAtlas', refreshAtlas),
    vscode.commands.registerCommand('switchboard.refreshView', refreshView),
    vscode.workspace.onDidChangeConfiguration(event => {
      if (event.affectsConfiguration('agentBrokerBridge')) {
        refreshView();
      }
    })
  );
}

function deactivate() {
  clearDashboardLaunch();
}

module.exports = {
  activate,
  deactivate,
  parseAtlasList,
  buildConsoleLaunch,
  atlasFileAllowed,
  brokerHome,
};
