'use strict';

const $ = id => document.getElementById(id);
const vm = {connected:false, status:null, tools:[], logs:[], cursor:0, poll:false, initial:true, seen:new Set(), errors:[]};
const permissions = [
  ['filesystem_enabled','Filesystem tools','List, search, read, and manage paths inside your selected scope.'],
  ['file_write_enabled','File changes','Create, edit, move, copy, extract, and delete files.'],
  ['shell_enabled','Commands and programs','PowerShell, background commands, program launches, and process control.'],
  ['desktop_control_enabled','Desktop input and window changes','Mouse, keyboard, window management, and control activation.'],
  ['ui_automation_enabled','UI Automation','Inspect and interact with supported Windows controls.'],
  ['screenshots_enabled','Screen capture','Capture screenshots, live frame bursts, and screen recordings.'],
  ['clipboard_enabled','Clipboard','Read and replace clipboard text through MCP tools.'],
  ['network_enabled','Network diagnostics','Inspect adapters and connections and test TCP reachability.'],
  ['git_enabled','Git inspection','Read working-tree status, diffs, and commit history.'],
  ['service_control_enabled','Service control','Start, stop, and restart services within your Windows permissions.']
];
const labels = {server:'Server',setup:'Setup',tunnel:'ChatGPT Tunnel',claude:'Claude',permissions:'Permissions',tools:'Tools',logs:'Logs',settings:'Settings'};

function text(id,value){$(id).textContent=value??'';}
function on(id,event,fn){if(!$(id))throw Error('Missing UI control: '+id);$(id).addEventListener(event,()=>Promise.resolve(fn()).catch(showError));}
function showError(error){toast(error.message||String(error),true);}
function toast(message,error=false){const row=document.createElement('div');row.className='notice-toast'+(error?' error':'');row.textContent=message;$('toasts').append(row);setTimeout(()=>row.remove(),6000);}
async function api(action,payload={}){
  if(!window.pywebview?.api)throw Error('The Windows desktop bridge is unavailable');
  const result=await window.pywebview.api.call(action,payload);
  if(!result?.ok)throw Error(result?.error||'The manager could not complete this action');
  return result.data;
}
function navigate(view){
  if(!labels[view])return;
  for(const node of document.querySelectorAll('.view'))node.classList.toggle('active',node.id==='view-'+view);
  for(const node of document.querySelectorAll('[data-view]'))node.classList.toggle('sidebar-item--active',node.dataset.view===view);
  text('topSection',labels[view]);
  if(view==='tools')renderTools();
  if(view==='claude')claudeRefresh().catch(showError);
  if(window.claudeChat){if(view==='claude')claudeChat.show();else claudeChat.hide();}
}
function appearance(config){
  const color=config.accent||'#3b82f6';
  document.documentElement.style.setProperty('--blue',color);
  document.documentElement.style.setProperty('--blue-dim',color+'1f');
  const rgb=[1,3,5].map(i=>parseInt(color.slice(i,i+2),16));
  document.documentElement.style.setProperty('--accent-contrast',(rgb[0]*.299+rgb[1]*.587+rgb[2]*.114)>166?'#111111':'#ffffff');
  document.body.dataset.theme=config.theme||'dark';
  document.body.classList.toggle('dashboard-density-compact',config.compact!==false);
  document.body.classList.toggle('dashboard-motion-off',config.motion===false);
}
function populate(config){
  $('tunnelId').value=config.tunnel_id||'';$('profile').value=config.profile||'windows-mcp';
  $('tunnelPath').value=config.tunnel_client||vm.status?.tunnel_path||'';
  $('adminMode').checked=!!config.admin_mode;
  $('allFiles').checked=!!config.allow_all_filesystem;$('allowedRoots').value=(config.allowed_roots||[]).join('\n');
  $('accent').value=config.accent;$('theme').value=config.theme;
  $('compact').checked=config.compact;$('motion').checked=config.motion;
  $('autoReconnect').checked=config.auto_reconnect;$('autoStart').checked=config.auto_start;$('runAtLogin').checked=config.run_at_login;
  for(const [key] of permissions)$('perm-'+key).checked=config[key]!==false;
  appearance(config);
}
function badge(id,label,kind=''){text(id,label);$(id).className='badge'+(kind?' '+kind:'');}
function duration(value){const n=Math.max(0,Math.floor(value||0));return [Math.floor(n/3600),Math.floor(n/60)%60,n%60].map(v=>String(v).padStart(2,'0')).join(':');}
function updateStatus(state){
  vm.status=state;const config=state.settings;const rt=state.runtime;
  text('version','v'+state.version);text('topState',rt.ready?'Tunnel connected':rt.state==='stopped'?'Tunnel stopped':rt.state.charAt(0).toUpperCase()+rt.state.slice(1));
  $('topDot').className='status-dot'+(rt.ready?' online':rt.pid?' busy':'');
  $('logDot').className=$('topDot').className;
  text('serverState',rt.ready?'Connected':rt.state.charAt(0).toUpperCase()+rt.state.slice(1));
  text('serverStateNote',rt.pid?'PID '+rt.pid+(rt.ready?' · ready':' · waiting for readiness'):'Start your secure connection');
  text('scopeState',config.allow_all_filesystem?'All locations':'Selected folders');text('scopeNote',config.allowed_roots.length+' allowed folder'+(config.allowed_roots.length===1?'':'s'));
  text('privilegeTag',state.is_admin?'Administrator session':'Standard privileges');
  badge('readyBadge',rt.ready?'CONNECTED':rt.pid?'CONNECTING':'OFFLINE',rt.ready?'good':rt.pid?'warn':'');
  badge('runtimeBadge',state.server_installed?'READY':'MISSING',state.server_installed?'good':'bad');
  badge('tunnelBadge',state.tunnel_installed?'INSTALLED':'NOT INSTALLED',state.tunnel_installed?'good':'warn');
  badge('credentialBadge',state.has_key?'AVAILABLE':'MISSING',state.has_key?'good':'warn');
  badge('adminBadge',state.is_admin?'ACTIVE':config.admin_mode?'ON NEXT LAUNCH':'OFF',state.is_admin?'warn':'');
  text('adminNote',state.is_admin?'To return to standard privileges, turn the launch option off and reopen the app normally.':'Windows will ask for approval before opening the elevated manager.');
  $('runAdmin').disabled=state.is_admin;$('healthButton').disabled=!rt.health_url;
  text('runtimePath',state.server_command.join(' '));text('dataPath',state.data_dir);text('uptime',duration(rt.uptime_seconds));
  text('connectionHint',rt.ready?'The tunnel is ready for ChatGPT tool discovery.':config.tunnel_id?(state.has_key?'Start the tunnel to connect.':'Enter an API key or import a credential in ChatGPT Tunnel.'):'Save your tunnel ID before connecting.');
  $('restartBanner').classList.toggle('hidden',!state.needs_restart);
  $('runtimeError').classList.toggle('hidden',!(rt.error||state.credential_error));text('runtimeError',rt.error||state.credential_error);
  const access=$('accessSummary');access.replaceChildren();
  for(const [key,title] of permissions.filter(([key])=>config[key]!==false).slice(0,5)){const item=document.createElement('span');item.textContent=title;access.append(item);}
  const active=state.operations.find(op=>op.state==='running');
  $('operationBanner').classList.toggle('hidden',!active);text('operationText',active?({'install':'Installing required components','update_tunnel':'Installing the official tunnel client','preflight':'Checking the Windows MCP runtime','configure':'Configuring your tunnel profile','doctor':'Running tunnel diagnostics','start':'Starting the tunnel','restart':'Restarting the tunnel'}[active.name]||'Working')+'…':'');
  keyControls();
  for(const op of state.operations){
    if(op.state==='running'||vm.seen.has(op.id))continue;
    vm.seen.add(op.id);if(vm.seen.size>50)vm.seen.delete(vm.seen.values().next().value);
    if(op.state==='error')toast(op.error,true);
    else if(op.name==='doctor'&&op.result?.local_only)toast('85 local tools verified. Hosted checks skipped.');
    else toast(({install:'Required components are ready',preflight:'Runtime check passed: 85 tools',configure:'Tunnel profile configured',doctor:'Tunnel diagnostics passed',start:'Tunnel process started',restart:'Tunnel restarted',update_tunnel:'Tunnel client installed'}[op.name]||'Completed'));
  }
  if(vm.initial){populate(config);vm.initial=false;}
}
function renderLogs(){
  const output=vm.logs.map(row=>{const date=new Date(row.time);return date.toLocaleTimeString([], {hour12:false})+'  '+row.level.toUpperCase().padEnd(5)+'  '+row.message;}).join('\n');
  text('logOutput',output.slice(-220000));if($('followLogs').checked)$('logOutput').scrollTop=$('logOutput').scrollHeight;
  const recent=$('recentLogs');recent.replaceChildren();
  for(const row of vm.logs.slice(-4).reverse()){
    const item=document.createElement('div');item.className='activity-row';
    const time=document.createElement('span');time.className='activity-time';time.textContent=new Date(row.time).toLocaleTimeString([], {hour12:false});
    const message=document.createElement('span');message.textContent=row.message.length>145?row.message.slice(0,142)+'…':row.message;
    item.append(time,message);recent.append(item);
  }
  if(!vm.logs.length){const empty=document.createElement('div');empty.className='empty';empty.textContent='No activity yet.';recent.append(empty);}
}
async function refresh(){
  if(vm.poll)return;vm.poll=true;
  try{
    const state=await api('status');vm.connected=true;$('bridgeError').classList.add('hidden');updateStatus(state);
    const batch=await api('logs',{after:vm.cursor});vm.cursor=batch.next_seq;
    if(batch.rows.length){vm.logs.push(...batch.rows);vm.logs=vm.logs.slice(-500);renderLogs();}
  }catch(error){vm.connected=false;text('topState','Manager connection unavailable');$('topDot').className='status-dot';}
  finally{vm.poll=false;}
}
async function save(changes,message='Saved'){
  const settings=await api('save_settings',{changes});if(vm.status)vm.status.settings=settings;
  populate(settings);if(message)toast(message);await refresh();return settings;
}
async function identity(quiet=false){
  const tunnel_id=$('tunnelId').value.trim();const profile=$('profile').value.trim();
  const current=vm.status?.settings;
  if(current&&current.tunnel_id===tunnel_id&&current.profile===profile)return;
  await save({tunnel_id,profile},quiet?'':'Tunnel identity saved');
}
function keyControls(){
  const state=vm.status;
  if(!state)return;
  const busy=state.operations.some(op=>op.state==='running');
  const locked=busy||!!state.runtime.wanted||!!state.runtime.pid;
  const field=$('runtimeKey'),typed=!!field.value.trim();
  field.disabled=locked;
  field.placeholder=state.has_key?'Key available - paste to replace':'Paste API key';
  $('rememberCredential').disabled=locked;
  $('saveKey').textContent=$('rememberCredential').checked?'Save API key':'Use for session';
  $('saveKey').disabled=locked||!typed;
  $('importCredential').disabled=locked;
  $('clearCredential').disabled=locked||!state.has_key;
  for(const button of document.querySelectorAll('[data-op]'))button.disabled=busy||(['start','restart'].includes(button.dataset.op)&&!state.has_key&&!typed);
}
async function submitKey(){
  const field=$('runtimeKey'),value=field.value.trim();
  if(!value)return;
  const remember=$('rememberCredential').checked;
  await api('set_key',{value,remember});
  if(field.value.trim()===value)field.value='';
  await refresh();
  toast(remember?'API key saved':'API key set for this session');
}
async function runOperation(name){
  if(['configure','doctor','start','restart'].includes(name)){
    await identity(true);
  }
  if(['doctor','start','restart'].includes(name))await submitKey();
  await api(name);await refresh();
}
function category(name){
  if(/^(inspect_video|get_video_frames|capture_screen_video|get_live_frames|detect_motion|compare_frames)$/.test(name))return 'Video';
  if(name.startsWith('git_'))return 'Git';
  if(/network|tcp_connection|resolve_dns/.test(name))return 'Network';
  if(/^(get_crash_events|inspect_authenticode|inspect_binary|inspect_archive|inspect_minidump|list_process_modules|get_process_tree|discover_toolchains)$/.test(name))return 'Diagnostics';
  if(/ui_element|window_ui|ui_at_point/.test(name))return 'UI Automation';
  if(/file|directory|^find_files|^copy_path|^move_path|^delete_path|^stat_path|archive|^recycle_path|^open_path|^search_text/.test(name))return 'Files';
  if(/job|^run_|^start_process|^stop_process/.test(name))return 'Commands';
  if(/window|screenshot|monitor|cursor|mouse|hotkey|type_text|clipboard|desktop/.test(name))return 'Desktop';
  return 'System';
}
function renderTools(){
  const query=$('toolSearch').value.trim().toLowerCase(),group=$('toolCategory').value;
  const rows=vm.tools.filter(tool=>(group==='all'||category(tool.name)===group)&&(!query||(tool.name+' '+tool.title+' '+tool.description+' '+category(tool.name)).toLowerCase().includes(query)));
  const list=$('toolsList');list.replaceChildren();text('toolCount',rows.length+' tool'+(rows.length===1?'':'s'));
  for(const tool of rows){
    const item=document.createElement('details');item.className='tool-item';
    const summary=document.createElement('summary');
    const icon=document.createElement('span');icon.className='badge';icon.textContent=category(tool.name);
    const heading=document.createElement('span'),title=document.createElement('span'),name=document.createElement('span');
    title.className='tool-title';title.textContent=tool.title||tool.name;name.className='tool-name';name.textContent=tool.name;heading.append(title,name);summary.append(icon,heading);
    const body=document.createElement('div');body.className='tool-body';
    const desc=document.createElement('p');desc.textContent=tool.description||'';
    const schema=document.createElement('pre');schema.textContent=JSON.stringify(tool.input_schema||{},null,2);body.append(desc,schema);item.append(summary,body);list.append(item);
  }
  if(!rows.length){const empty=document.createElement('div');empty.className='empty';empty.textContent='No matching tools.';list.append(empty);}
}
function makePermissions(){
  const host=$('permissionsList');
  for(const [id,title,description] of permissions){
    const label=document.createElement('label');label.className='settings-toggle-row';
    const words=document.createElement('span'),head=document.createElement('strong'),detail=document.createElement('small');head.textContent=title;detail.textContent=description;words.append(head,detail);
    const control=document.createElement('span');control.className='toggle-switch';
    const input=document.createElement('input');input.type='checkbox';input.id='perm-'+id;input.checked=true;
    const track=document.createElement('span');track.className='toggle-track';const thumb=document.createElement('span');thumb.className='toggle-thumb';track.append(thumb);control.append(input,track);label.append(words,control);host.append(label);
  }
}
const CLAUDE_PRESETS=[
  ['PC checkup','Check my disk space, memory use and running processes, then tell me anything that needs attention.'],
  ['Clean up Downloads','List the largest and oldest files in my Downloads folder and suggest what to delete. Ask before deleting anything.'],
  ['What’s on screen?','Take a screenshot, describe which windows are open, and summarize what I am working on.'],
  ['Network check','Check my network adapters and connectivity and explain any problems you find.'],
  ['Git status','Find Git repositories in my user folder and summarize uncommitted changes in each.'],
  ['Startup apps','List programs that start with Windows and point out any that slow down sign-in.']
];
const claudeVm={busy:false,status:null,savedKey:''};
function renderClaude(st){
  claudeVm.status=st;
  const cli=!!st.cli;
  badge('claudeAskBadge',cli?'READY':'CLAUDE CODE NEEDED',cli?'good':'warn');
  badge('claudeCodeBadge',!cli?'NOT INSTALLED':st.code_configured?'CONNECTED':'NOT ADDED',st.code_configured?'good':cli?'':'warn');
  badge('claudeDesktopBadge',!st.desktop_installed?'NOT INSTALLED':st.desktop_configured?'CONNECTED':'NOT ADDED',st.desktop_configured?'good':st.desktop_installed?'':'warn');
  text('claudeCliPath',cli?'Claude Code: '+st.cli:'Claude Code was not found on PATH. Install it, then reopen this tab.');
  const found=st.desktop.filter(d=>d.installed);
  text('claudeDesktopPath',found.length?found.map(d=>d.path).join('\n'):'Claude Desktop config folder not found. Install Claude Desktop and open it once.');
  for(const id of ['claudeAsk','claudeChatAsk','claudeCodeAdd','claudeCodeRemove'])$(id).disabled=claudeVm.busy||!cli;
  $('claudeCodeRemove').disabled=claudeVm.busy||!st.code_configured;
  $('claudeDesktopAdd').disabled=claudeVm.busy||!st.desktop_installed;
  $('claudeDesktopRemove').disabled=claudeVm.busy||!st.desktop_configured;
  renderSaved(st.prompts||[]);
}
function renderSaved(list){
  const key=JSON.stringify(list);if(key===claudeVm.savedKey)return;claudeVm.savedKey=key;
  if(!list.length){const p=document.createElement('p');p.className='empty';p.textContent='No saved prompts yet.';$('claudeSaved').replaceChildren(p);return;}
  $('claudeSaved').replaceChildren(...list.map((item,i)=>{
    const row=document.createElement('div');row.className='saved-row';
    const use=document.createElement('button');use.className='saved-use';use.textContent=item.title;use.title=item.text;
    use.addEventListener('click',()=>{$('claudePrompt').value=item.text;$('claudeTitle').value=item.title;$('claudePrompt').focus();});
    const del=document.createElement('button');del.className='saved-del';del.textContent='Remove';del.setAttribute('aria-label','Remove '+item.title);
    del.addEventListener('click',()=>api('claude_delete_prompt',{index:i}).then(renderSaved).catch(showError));
    row.append(use,del);return row;
  }));
}
async function claudeRefresh(){renderClaude(await api('claude_status'));}
async function claudeRun(action,payload,message){
  if(claudeVm.busy)return;claudeVm.busy=true;if(claudeVm.status)renderClaude(claudeVm.status);
  try{const result=await api(action,payload);toast(typeof message==='function'?message(result):message);return result;}
  finally{claudeVm.busy=false;await claudeRefresh().catch(()=>{});}
}
function claudePrompt(){const value=$('claudePrompt').value.trim();if(!value){$('claudePrompt').focus();throw Error('Write a prompt first');}return value;}
function bindClaude(){
  window.claudeChat=new ClaudeChat({root:$('claudeChats'),device:'PC',toast:(m,e)=>toast(m,!!e),
    call:(method,path,body)=>api('claude_chats',{method,path,body:body||{}}),
    openTerminal:session=>api('claude_resume',{session})});
  on('claudeChatAsk','click',()=>{const prompt=claudePrompt();claudeChat.compose(prompt);claudeChat.model.value=$('claudeModel').value;claudeChat.send();$('claudeChats').scrollIntoView({behavior:'smooth'});});
  $('claudePresets').replaceChildren(...CLAUDE_PRESETS.map(([title,body])=>{const b=document.createElement('button');b.className='chip';b.textContent=title;b.addEventListener('click',()=>{$('claudePrompt').value=body;$('claudePrompt').focus();});return b;}));
  on('claudeAsk','click',()=>claudeRun('claude_ask',{prompt:claudePrompt(),model:$('claudeModel').value},'Claude Code is opening in a new window'));
  on('claudeSavePrompt','click',async()=>{renderSaved(await api('claude_save_prompt',{prompt:claudePrompt(),title:$('claudeTitle').value}));$('claudeTitle').value='';toast('Prompt saved');});
  on('claudeClearPrompt','click',()=>{$('claudePrompt').value='';$('claudeTitle').value='';$('claudePrompt').focus();});
  $('claudePrompt').addEventListener('keydown',event=>{if(event.key==='Enter'&&(event.ctrlKey||event.metaKey)){event.preventDefault();$('claudeAsk').click();}});
  on('claudeDesktopAdd','click',()=>claudeRun('claude_desktop',{enable:true},r=>r.restart_required?'Added. Quit Claude Desktop from the tray and reopen it.':'Claude Desktop is already set up'));
  on('claudeDesktopRemove','click',()=>claudeRun('claude_desktop',{enable:false},'Removed from Claude Desktop. Restart Claude to apply.'));
  on('claudeCodeAdd','click',()=>claudeRun('claude_code',{enable:true},'Added to Claude Code. Run claude and type /mcp to check.'));
  on('claudeCodeRemove','click',()=>claudeRun('claude_code',{enable:false},'Removed from Claude Code'));
  on('claudeCopyCode','click',async()=>{await api('claude_copy_code');toast('Claude Code command copied. Paste it into PowerShell.');});
  on('claudeCopyDesktop','click',async()=>{await api('claude_copy_desktop');toast('Claude Desktop config copied');});
}
function bind(){
  bindClaude();
  makePermissions();
  for(const node of document.querySelectorAll('[data-view]'))node.addEventListener('click',()=>navigate(node.dataset.view));
  for(const node of document.querySelectorAll('[data-nav]'))node.addEventListener('click',()=>navigate(node.dataset.nav));
  for(const node of document.querySelectorAll('[data-op]'))node.addEventListener('click',()=>runOperation(node.dataset.op).catch(showError));
  for(const node of document.querySelectorAll('[data-link]'))node.addEventListener('click',()=>api('open_link',{name:node.dataset.link}).catch(showError));
  for(const node of document.querySelectorAll('[data-action]'))node.addEventListener('click',async()=>{
    try{if(node.dataset.action==='stop'){await api('stop');await refresh();}else if(node.dataset.action.startsWith('open_'))await api('open_folder',{name:node.dataset.action.slice(5)});}catch(error){showError(error);}
  });
  on('clearInterface','click',async()=>{
    const result=await api('clear_interface');
    window.location.replace(result.path);
  });
  on('browseTunnel','click',async()=>{const path=await api('browse',{kind:'tunnel'});if(path)$('tunnelPath').value=path;});
  on('saveTunnelPath','click',()=>save({tunnel_client:$('tunnelPath').value.trim()},'Tunnel client path saved'));
  on('saveIdentity','click',()=>identity());
  on('runtimeKey','input',keyControls);
  on('rememberCredential','change',keyControls);
  on('saveKey','click',submitKey);
  on('importCredential','click',async()=>{const result=await api('import_credential',{remember:$('rememberCredential').checked});if(result.imported){$('runtimeKey').value='';await refresh();toast('Tunnel credential imported');}});
  on('clearCredential','click',async()=>{await api('clear_credential');$('runtimeKey').value='';await refresh();toast('Tunnel credential removed');});
  on('importExisting','click',async()=>{await api('import_existing',{import_key:$('importKey').checked});vm.initial=true;await refresh();toast('Existing setup imported');});
  on('addFolder','click',async()=>{const folder=await api('browse',{kind:'folder'});if(folder){const paths=$('allowedRoots').value.split('\n').map(v=>v.trim()).filter(Boolean);if(!paths.some(v=>v.toLowerCase()===folder.toLowerCase()))paths.push(folder);$('allowedRoots').value=paths.join('\n');}});
  on('savePermissions','click',()=>save({admin_mode:$('adminMode').checked,allow_all_filesystem:$('allFiles').checked,
    allowed_roots:$('allowedRoots').value.split('\n').map(v=>v.trim()).filter(Boolean),...Object.fromEntries(permissions.map(([id])=>[id,$('perm-'+id).checked]))},'Permissions saved'));
  on('runAdmin','click',()=>api('elevate'));
  on('copyStdio','click',async()=>{await api('copy_stdio');toast('MCP stdio configuration copied');});
  on('exportLogs','click',async()=>{const result=await api('export_diagnostics');toast('Exported: '+result.path);});
  on('clearLogs','click',async()=>{await api('clear_logs');vm.logs=[];renderLogs();toast('Logs cleared');});
  on('savePreferences','click',()=>save({accent:$('accent').value,theme:$('theme').value,compact:$('compact').checked,motion:$('motion').checked,
    auto_reconnect:$('autoReconnect').checked,auto_start:$('autoStart').checked,run_at_login:$('runAtLogin').checked},'Preferences saved'));
  for(const node of document.querySelectorAll('[data-color]'))node.addEventListener('click',()=>{$('accent').value=node.dataset.color;previewAppearance();});
  const previewAppearance=()=>appearance({accent:$('accent').value,theme:$('theme').value,compact:$('compact').checked,motion:$('motion').checked});
  for(const id of ['accent','theme','compact','motion'])on(id,'input',previewAppearance);
  on('toolSearch','input',renderTools);on('toolCategory','change',renderTools);
}
async function ready(){
  bind();await refresh();
  try{vm.tools=await api('tools');renderTools();text('stdioPreview',await api('stdio_config'));}catch(error){showError(error);}
  setInterval(refresh,1500);
}
window.addEventListener('error',event=>{vm.errors.push(event.message);vm.errors=vm.errors.slice(-20);});
window.WindowsMCP={navigate,inspect:()=>({connected:vm.connected,version:vm.status?.version,views:document.querySelectorAll('.view').length,
  catalogCount:vm.tools.length,permissionControls:document.querySelectorAll('#permissionsList input').length,adminDefaultOff:!$('adminMode').checked,
  currentView:document.querySelector('.view.active')?.id,accent:getComputedStyle(document.documentElement).getPropertyValue('--blue').trim(),
  bodyWidth:document.body.clientWidth,overflow:document.documentElement.scrollWidth>document.documentElement.clientWidth,errors:[...vm.errors]})};
window.WindowsMCP.inspectLayouts=()=>{
  const previous=document.querySelector('.view.active')?.id.slice(5)||'server';const checks={};
  for(const view of Object.keys(labels)){
    navigate(view);const node=$('view-'+view);
    checks[view]={visible:getComputedStyle(node).display!=='none',overflow:node.scrollWidth>node.clientWidth+1};
  }
  navigate(previous);const before=$('accent').value;
  $('accent').value='#8b5cf6';$('accent').dispatchEvent(new Event('input'));
  const changed=getComputedStyle(document.documentElement).getPropertyValue('--blue').trim()==='#8b5cf6';
  $('accent').value=before;$('accent').dispatchEvent(new Event('input'));
  return {views:checks,accent_preview_applies:changed};
};
if(window.pywebview?.api)ready().catch(showError);else window.addEventListener('pywebviewready',()=>ready().catch(showError),{once:true});
setTimeout(()=>{if(!vm.connected)$('bridgeError').classList.remove('hidden');},12000);
