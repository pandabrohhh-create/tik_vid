'use strict';
const $ = id => document.getElementById(id);
let current = null, settings = null, pollTimer = null;
let imageSelection = new Set();

async function api(path, data, method = 'POST') {
  const response = await fetch('/api/' + path, data === undefined ? {} : {
    method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
  });
  let result;
  try { result = await response.json(); } catch { throw new Error('服务返回异常，请检查后台是否正常运行'); }
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请求参数无效，请检查输入');
  return result;
}
function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}
function status(text, error = false) {
  $('status').textContent = text; $('status').classList.toggle('error', error);
}
function bytes(value) {
  if (!value) return '0 B';
  if (value >= 1024 ** 3) return (value / 1024 ** 3).toFixed(2) + ' GB';
  return value >= 1024 ** 2 ? (value / 1024 ** 2).toFixed(2) + ' MB' : (value / 1024).toFixed(1) + ' KB';
}
function selected() { return current ? [...current.videos, ...current.images].find(x => x.id === $('quality').value) : null; }
function qualityDetail() {
  const r = selected(); if (!r) return;
  $('quality-detail').textContent = [r.codec, r.bitrate ? (r.bitrate / 1000000).toFixed(2) + ' Mbps' : null,
    r.size_bytes ? bytes(r.size_bytes) : '大小待下载时获取'].filter(Boolean).join(' · ');
}
function updateImageSelection() {
  const total = current?.images.length || 0;
  $('image-count').textContent = `已选 ${imageSelection.size} / 共 ${total} 张`;
  $('select-images').checked = total > 0 && imageSelection.size === total;
  $('select-images').indeterminate = imageSelection.size > 0 && imageSelection.size < total;
  $('download-selected').disabled = imageSelection.size === 0;
}
function renderResources() {
  $('video-resources').hidden = !current.videos.length;
  $('image-resources').hidden = !current.images.length;
  $('quality-bar').hidden = !current.videos.length;
  $('quality-detail').hidden = !current.videos.length;
  $('variant-count').textContent = current.videos.length + ' 个档位';
  $('rendition-note').textContent = current.rendition_note || '列出平台当前返回的全部档位；相同分辨率的不同编码或码率分别保留。';
  $('video-list').replaceChildren(...current.videos.map(resource => {
    const row = el('tr'), action = el('td'), download = el('button', '下载此画质', 'secondary');
    download.addEventListener('click', () => addDownload([resource])); action.append(download);
    const quality = el('td'); quality.append(el('div', resource.label));
    const codec = [resource.codec, resource.bitrate ? (resource.bitrate / 1000000).toFixed(2) + ' Mbps' : '码率未知'].join(' · ');
    row.append(quality, el('td', codec), el('td', resource.size_bytes ? bytes(resource.size_bytes) : '待获取'), action);
    return row;
  }));
  imageSelection = new Set(current.images.map(image => image.id));
  $('image-grid').replaceChildren(...current.images.map((resource, index) => {
    const card = el('article', undefined, 'image-card'), preview = el('div', undefined, 'image-preview');
    const image = el('img'); image.alt = `图片 ${index + 1}`; image.loading = 'lazy'; image.decoding = 'async';
    image.src = '/api/preview/' + encodeURIComponent(current.id) + '/' + encodeURIComponent(resource.id);
    const failure = el('span', '预览加载失败，可尝试下载或重新解析', 'preview-error'); failure.hidden = true;
    image.addEventListener('error', () => { image.hidden = true; failure.hidden = false; });
    const label = el('label', undefined, 'image-check'), checkbox = el('input');
    checkbox.type = 'checkbox'; checkbox.checked = true; checkbox.dataset.imageId = resource.id;
    checkbox.setAttribute('aria-label', `选择图片 ${index + 1}`);
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) imageSelection.add(resource.id); else imageSelection.delete(resource.id);
      updateImageSelection();
    });
    label.append(checkbox, el('span', String(index + 1))); preview.append(image, failure, label);
    const download = el('button', '↓ 下载此图片', 'primary');
    download.addEventListener('click', () => addDownload([resource]));
    const dimensions = resource.width && resource.height ? `${resource.width} × ${resource.height}` : `图片 ${index + 1}`;
    card.append(preview, el('div', dimensions, 'muted'), download); return card;
  }));
  updateImageSelection();
}
async function parse(refresh = false) {
  if (!$('share').value.trim()) { status('请先粘贴一条抖音、微博或 Instagram 链接。', true); $('share').focus(); return; }
  $('parse').disabled = true; $('refresh').disabled = true; $('result').hidden = true;
  current = null; status('正在解析作品信息…');
  const started = performance.now();
  try {
    current = await api('parse', {text: $('share').value.trim(), refresh});
    $('title').textContent = current.title; $('author').textContent = current.author;
    $('parse-meta').textContent = [current.platform_name, current.video_id, current.extractor, current.cache_hit ? '缓存命中' : '实时解析', current.elapsed_ms + ' ms'].filter(Boolean).join(' · ');
    $('quality-note').textContent = current.quality_note;
    $('cover').hidden = !current.has_cover;
    if (current.has_cover) $('cover').src = '/api/cover/' + encodeURIComponent(current.id);
    else $('cover').removeAttribute('src');
    $('quality').replaceChildren(...[...current.videos, ...current.images].map(resource => {
      const option = el('option', resource.label); option.value = resource.id; return option;
    }));
    $('download-all').hidden = !current.images.length;
    qualityDetail(); renderResources(); $('result').hidden = false;
    status('解析完成 · ' + ((performance.now() - started) / 1000).toFixed(2) + ' 秒');
  } catch (error) { status(error.message, true); }
  finally { $('parse').disabled = false; $('refresh').disabled = false; }
}
async function addDownload(resources) {
  if (!current) return;
  const resultId = current.id;
  $('download').disabled = true; $('download-all').disabled = true; $('download-selected').disabled = true;
  let added = 0;
  try {
    for (const resource of resources) {
      await api('download', {result_id: resultId, resource_id: resource.id}); added++;
    }
    status(`已添加 ${added} 个下载任务。文件将保存在下方显示的本地目录。`);
  } catch (error) { status((added ? `已添加 ${added} 个任务。` : '') + error.message, true); }
  finally { $('download').disabled = false; $('download-all').disabled = false; updateImageSelection(); await loadJobs(); }
}
function empty(title, text) {
  const node = el('div', undefined, 'empty'); node.append(el('span', '↓', 'empty-icon'), el('h3', title), el('p', text)); return node;
}
function jobRow(job) {
  const row = el('div', undefined, 'job'), body = el('div', undefined, 'job-body'), actions = el('div', undefined, 'job-actions');
  const labels = {queued: '等待下载', downloading: '正在下载', completed: '已保存', failed: '下载失败', cancelled: '已取消'};
  body.append(el('div', job.title, 'job-title'));
  if (job.state === 'downloading' || job.state === 'queued') {
    const progress = el('progress'); progress.max = job.total || 1;
    if (job.total) progress.value = job.received;
    progress.setAttribute('aria-label', '下载进度'); body.append(progress);
    const cancel = el('button', '取消', 'text-button');
    cancel.addEventListener('click', async () => { try { await api('jobs/' + job.id + '/cancel', {}); await loadJobs(); } catch (e) { status(e.message, true); } });
    actions.append(cancel);
  }
  const progressText = job.state === 'downloading' ? ` · ${bytes(job.received)} / ${job.total ? bytes(job.total) : '未知大小'} · ${bytes(job.speed)}/s` : '';
  body.append(el('div', (labels[job.state] || job.state) + progressText + (job.error ? ' · ' + job.error : ''), 'job-meta' + (job.error ? ' error-text' : '')));
  if (job.state === 'completed') {
    if (job.verified_media?.width) body.append(el('div', `实测 ${job.verified_media.width} × ${job.verified_media.height} · ${job.verified_media.duration_seconds || '?'} 秒`, 'job-meta'));
    body.append(el('div', `${job.filename} · ${bytes(job.received)} · ${new Date(job.created_at).toLocaleString('zh-CN')}`, 'job-meta'));
    const link = el('a', '另存一份'); link.href = '/api/files/' + encodeURIComponent(job.id); link.download = ''; actions.append(link);
  }
  row.append(el('div', job.state === 'completed' ? '✓' : '↓', 'job-icon'), body, actions); return row;
}
let jobsLoading = false;
async function loadJobs() {
  if (jobsLoading) return; jobsLoading = true; clearTimeout(pollTimer);
  try {
    const {items} = await api('jobs');
    const active = items.filter(j => ['queued', 'downloading'].includes(j.state)).length;
    $('job-count').textContent = active + ' 进行中';
    $('jobs').replaceChildren(...(items.length ? items.map(jobRow) : [empty('暂无下载任务', '解析视频后，选择画质并添加下载')]));
    if (active) pollTimer = setTimeout(loadJobs, 1000);
  } catch (e) { status('任务状态读取失败：' + e.message, true); pollTimer = setTimeout(loadJobs, 5000); }
  finally { jobsLoading = false; }
}
async function loadHistory() {
  try { const {items} = await api('history'); $('history-list').replaceChildren(...(items.length ? items.map(jobRow) : [empty('还没有保存记录', '完成的下载会出现在这里')])); }
  catch (e) { $('history-list').replaceChildren(el('p', e.message, 'muted')); }
}
async function loadSettings() {
  settings = await api('settings');
  $('save-location').textContent = settings.resolved_download_dir;
  $('save-dir').value = settings.download_dir; $('user-agent').value = settings.user_agent;
  $('cookie-state').textContent = settings.has_cookie ? '（已保存）' : '（未设置）';
  $('weibo-cookie-state').textContent = settings.has_weibo_cookie ? '（已保存）' : '（未设置）';
  $('instagram-cookie-state').textContent = settings.has_instagram_cookie ? '（已保存）' : '（未设置）';
  $('cookie').value = ''; $('clear-cookie').checked = false;
  $('weibo-cookie').value = ''; $('clear-weibo-cookie').checked = false;
  $('instagram-cookie').value = ''; $('clear-instagram-cookie').checked = false;
}
document.querySelectorAll('.nav').forEach(button => button.addEventListener('click', () => {
  document.querySelectorAll('.page').forEach(page => page.hidden = page.id !== button.dataset.page);
  document.querySelectorAll('.nav').forEach(nav => nav.classList.toggle('active', nav === button));
  if (button.dataset.page === 'history') loadHistory();
}));
$('parse').addEventListener('click', () => parse());
$('refresh').addEventListener('click', () => parse(true));
$('share').addEventListener('keydown', event => { if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !$('parse').disabled) parse(); });
$('paste').addEventListener('click', async () => {
  try { $('share').value = await navigator.clipboard.readText(); $('share').focus(); }
  catch { status('无法访问剪贴板，请在输入框内按 Ctrl + V 粘贴。'); $('share').focus(); }
});
$('quality').addEventListener('change', qualityDetail);
$('cover').addEventListener('error', () => $('cover').hidden = true);
$('download').addEventListener('click', () => { const r = selected(); if (r) addDownload([r]); });
$('download-all').addEventListener('click', () => { if (current) addDownload(current.images); });
$('download-selected').addEventListener('click', () => { if (current) addDownload(current.images.filter(image => imageSelection.has(image.id))); });
$('select-images').addEventListener('change', () => {
  imageSelection = new Set($('select-images').checked ? current.images.map(image => image.id) : []);
  $('image-grid').querySelectorAll('input[type=checkbox]').forEach(input => { input.checked = imageSelection.has(input.dataset.imageId); });
  updateImageSelection();
});
$('refresh-jobs').addEventListener('click', loadJobs);
$('refresh-history').addEventListener('click', loadHistory);
$('settings').addEventListener('click', async () => {
  try { await loadSettings(); $('settings-status').textContent = ''; $('settings-dialog').showModal(); }
  catch (e) { status(e.message, true); }
});
$('close-settings').addEventListener('click', () => $('settings-dialog').close());
$('settings-dialog').addEventListener('close', () => {
  $('cookie').value = ''; $('weibo-cookie').value = ''; $('instagram-cookie').value = '';
});
$('settings-form').addEventListener('submit', async event => {
  event.preventDefault();
  const cookie = $('clear-cookie').checked ? '' : ($('cookie').value.trim() || null);
  const weibo_cookie = $('clear-weibo-cookie').checked ? '' : ($('weibo-cookie').value.trim() || null);
  const instagram_cookie = $('clear-instagram-cookie').checked ? '' : ($('instagram-cookie').value.trim() || null);
  try {
    await api('settings', {
      download_dir: $('save-dir').value.trim(),
      user_agent: $('user-agent').value.trim(),
      cookie, weibo_cookie, instagram_cookie
    }, 'PUT');
    await loadSettings(); $('settings-dialog').close(); current = null; $('result').hidden = true; status('设置已保存。请重新解析作品。');
  } catch (e) { $('settings-status').textContent = e.message; $('settings-status').className = 'error'; }
});
loadSettings().catch(e => status(e.message, true));
loadJobs();
