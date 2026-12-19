'use strict';
const $ = id => document.getElementById(id);
let current = null, settings = null, pollTimer = null, toastTimer = null;
let imageSelection = new Set();
let historyItems = [];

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

function svgIcon(kind) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('width', kind === 'arrow' ? '14' : '20');
  svg.setAttribute('height', kind === 'arrow' ? '14' : '20');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', kind === 'check' ? '2.2' : '1.9');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  const add = (tag, attrs) => {
    const n = document.createElementNS(ns, tag);
    Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v));
    svg.append(n);
  };
  if (kind === 'check') {
    add('polyline', {points: '20 6 9 17 4 12'});
  } else if (kind === 'clock') {
    add('circle', {cx: '12', cy: '12', r: '9'});
    add('polyline', {points: '12 7 12 12 15 14'});
  } else if (kind === 'error') {
    add('circle', {cx: '12', cy: '12', r: '9'});
    add('line', {x1: '15', y1: '9', x2: '9', y2: '15'});
    add('line', {x1: '9', y1: '9', x2: '15', y2: '15'});
  } else if (kind === 'arrow') {
    add('line', {x1: '5', y1: '12', x2: '19', y2: '12'});
    add('polyline', {points: '13 6 19 12 13 18'});
  } else {
    add('path', {d: 'M12 4v11'});
    add('polyline', {points: '7 11 12 16 17 11'});
    add('line', {x1: '5', y1: '20', x2: '19', y2: '20'});
  }
  return svg;
}

function showToast(msg) {
  const node = $('toast');
  node.textContent = msg;
  node.classList.add('is-show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove('is-show'), 2400);
}

function status(text, error = false) {
  $('status').textContent = text;
  $('status').classList.toggle('is-error', error);
}

function bytes(value) {
  if (!value) return '0 B';
  if (value >= 1024 ** 3) return (value / 1024 ** 3).toFixed(2) + ' GB';
  return value >= 1024 ** 2 ? (value / 1024 ** 2).toFixed(2) + ' MB' : (value / 1024).toFixed(1) + ' KB';
}

function formatBitrate(bitrate, fallback = '未知') {
  if (!bitrate) return fallback;
  return bitrate >= 1000000 ? (bitrate / 1000000).toFixed(2) + ' Mbps' : Math.round(bitrate / 1000) + ' kbps';
}

function selected() {
  return current ? [...current.videos, ...(current.audios || []), ...current.images].find(x => x.id === $('quality').value) : null;
}

function qualityDetail() {
  const r = selected();
  if (!r) return;
  $('sumCodec').textContent = r.codec || '未知';
  $('sumRate').textContent = formatBitrate(r.bitrate, r.extract_audio ? '保留原码率' : '未知');
  $('sumSize').textContent = r.size_bytes ? bytes(r.size_bytes) : (r.extract_audio ? '提取后生成' : '待获取');
}

function updateImageSelection() {
  const total = current?.images.length || 0;
  $('image-count').textContent = `已选 ${imageSelection.size} / 共 ${total} 张`;
  $('select-images').checked = total > 0 && imageSelection.size === total;
  $('select-images').indeterminate = imageSelection.size > 0 && imageSelection.size < total;
  $('download-selected').disabled = imageSelection.size === 0;
  $('image-grid').querySelectorAll('.photo-item').forEach(card => {
    card.classList.toggle('is-selected', imageSelection.has(card.dataset.imageId));
  });
}

function renderResources() {
  const audios = current.audios || [];
  const hasVideos = current.videos.length > 0;
  const hasAudios = audios.length > 0;
  const hasImages = current.images.length > 0;
  $('video-resources').hidden = !hasVideos;
  $('audio-resources').hidden = !hasAudios;
  $('image-resources').hidden = !hasImages;
  $('quality-bar').hidden = !(hasVideos || hasAudios);
  $('variant-count').textContent = current.videos.length + ' 个档位';
  $('rendition-note').textContent = current.rendition_note || '列出平台当前返回的全部档位；相同分辨率的不同编码或码率分别保留。';

  $('video-list').replaceChildren(...current.videos.map((resource, idx) => {
    const row = el('tr');
    const qCell = el('td');
    const nameLine = el('span', undefined, 'q-name');
    const parts = resource.label.split(' · ');
    const isBest = parts.includes('最佳可用');
    const mainTitle = parts.filter(p => p !== '最佳可用').slice(0, 2).join(' · ') || resource.label;
    nameLine.append(document.createTextNode(mainTitle));
    if (isBest || idx === 0 && !resource.label.startsWith('轮播视频') && !resource.label.startsWith('实况视频')) {
      nameLine.append(el('span', '最佳可用', 'best-badge'));
    }
    const dimSub = [
      resource.width && resource.height ? `${resource.width} × ${resource.height}` : null,
      resource.fps ? `${resource.fps}fps` : null,
      resource.dimensions_verified ? '文件实测' : null,
    ].filter(Boolean).join(' · ');
    qCell.append(nameLine);
    if (dimSub) qCell.append(el('span', dimSub, 'q-sub'));

    const codecText = [resource.codec || '未知', formatBitrate(resource.bitrate, '码率未知')].join(' · ');
    const sizeText = resource.size_bytes ? bytes(resource.size_bytes) : '待获取';

    const actionCell = el('td', undefined, 'td-right');
    const dlBtn = el('button', '下载此画质', 'btn btn-secondary btn-sm');
    dlBtn.type = 'button';
    dlBtn.addEventListener('click', () => addDownload([resource]));
    actionCell.append(dlBtn);

    row.append(qCell, el('td', codecText), el('td', sizeText), actionCell);
    return row;
  }));

  $('audio-count').textContent = audios.length + ' 个音轨';
  const hasNativeAudio = audios.some(a => !a.extract_audio);
  $('audio-note').textContent = hasNativeAudio
    ? '原生纯音频流，直接保存且不下载视频画面'
    : '通过本地 ffmpeg 从视频流无损提取纯音频，不转码';
  $('audio-list').replaceChildren(...audios.map((resource, idx) => {
    const row = el('tr');
    const qCell = el('td');
    const nameLine = el('span', undefined, 'q-name');
    nameLine.append(document.createTextNode(resource.item_label || '纯音频'));
    nameLine.append(el('span', resource.extract_audio ? '无损提取' : '原生音频', 'audio-badge'));
    if (idx === 0 && !resource.multi_clip) {
      nameLine.append(el('span', '推荐', 'best-badge'));
    }
    const subText = resource.extract_audio
      ? '从视频流无损剥离音轨保存，不含画面'
      : `仅下载 ${(resource.ext || 'audio').toUpperCase()} 音频流，不含画面`;
    qCell.append(nameLine, el('span', subText, 'q-sub'));

    const codecText = [
      resource.codec || '未知',
      formatBitrate(resource.bitrate, resource.extract_audio ? '保留原码率' : '码率未知'),
    ].join(' · ');
    const sizeText = resource.size_bytes ? bytes(resource.size_bytes) : (resource.extract_audio ? '提取后生成' : '待获取');

    const actionCell = el('td', undefined, 'td-right');
    const dlBtn = el('button', '下载纯音频', 'btn btn-secondary btn-sm');
    dlBtn.type = 'button';
    dlBtn.addEventListener('click', () => addDownload([resource]));
    actionCell.append(dlBtn);

    row.append(qCell, el('td', codecText), el('td', sizeText), actionCell);
    return row;
  }));

  $('image-total-badge').textContent = current.images.length + ' 张原图';
  imageSelection = new Set(current.images.map(image => image.id));
  $('image-grid').replaceChildren(...current.images.map((resource, index) => {
    const card = el('article', undefined, 'photo-item is-selected');
    card.dataset.imageId = resource.id;
    const thumb = el('div', undefined, 'photo-thumb');
    const image = el('img');
    image.alt = `图片 ${index + 1}`;
    image.loading = 'lazy';
    image.decoding = 'async';
    image.src = '/api/preview/' + encodeURIComponent(current.id) + '/' + encodeURIComponent(resource.id);
    const failure = el('span', '预览加载失败，可尝试下载或重新解析', 'preview-error');
    failure.hidden = true;
    image.addEventListener('error', () => { image.hidden = true; failure.hidden = false; });

    const pill = el('label', undefined, 'photo-check-pill');
    const checkbox = el('input', undefined, 'custom-check photo-check');
    checkbox.type = 'checkbox';
    checkbox.checked = true;
    checkbox.dataset.imageId = resource.id;
    checkbox.setAttribute('aria-label', `选择图片 ${index + 1}`);
    pill.addEventListener('click', e => e.stopPropagation());
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) imageSelection.add(resource.id); else imageSelection.delete(resource.id);
      updateImageSelection();
    });
    thumb.addEventListener('click', () => {
      checkbox.checked = !checkbox.checked;
      if (checkbox.checked) imageSelection.add(resource.id); else imageSelection.delete(resource.id);
      updateImageSelection();
    });
    pill.append(checkbox, el('span', String(index + 1).padStart(2, '0')));
    thumb.append(image, failure, pill);

    const foot = el('div', undefined, 'photo-foot');
    const dimensions = resource.width && resource.height ? `${resource.width} × ${resource.height}` : `图片 ${index + 1}`;
    const dlBtn = el('button', '下载此图片', 'btn-text');
    dlBtn.type = 'button';
    dlBtn.addEventListener('click', () => addDownload([resource]));
    foot.append(el('span', dimensions, 'photo-dim'), dlBtn);

    card.append(thumb, foot);
    return card;
  }));
  updateImageSelection();
}

async function parse(refresh = false) {
  if (!$('share').value.trim()) {
    status('请先粘贴一条抖音、微博、Instagram 或 YouTube 链接。', true);
    $('share').focus();
    return;
  }
  $('parse').disabled = true;
  $('refresh').disabled = true;
  $('result').hidden = true;
  current = null;
  status('正在解析作品信息…');
  const started = performance.now();
  try {
    current = await api('parse', {text: $('share').value.trim(), refresh});
    $('title').textContent = current.title;
    $('author').textContent = current.author;
    $('parse-meta').textContent = [
      current.platform_name,
      current.video_id,
      current.extractor,
      current.cache_hit ? '缓存命中' : '实时解析',
      (current.elapsed_ms / 1000).toFixed(2) + ' 秒'
    ].filter(Boolean).join(' · ');
    $('quality-note').textContent = current.quality_note || '已提取全部可用画质 · 直接保存，不转码';
    $('cover-wrap').hidden = !current.has_cover;
    if (current.has_cover) $('cover').src = '/api/cover/' + encodeURIComponent(current.id);
    else $('cover').removeAttribute('src');

    const audios = current.audios || [];
    const selectNodes = [];
    if (current.videos.length && audios.length) {
      const vg = document.createElement('optgroup');
      vg.label = '视频画质';
      current.videos.forEach(resource => {
        const option = el('option', resource.label);
        option.value = resource.id;
        vg.append(option);
      });
      const ag = document.createElement('optgroup');
      ag.label = '纯音频（仅 Audio）';
      audios.forEach(resource => {
        const option = el('option', resource.label);
        option.value = resource.id;
        ag.append(option);
      });
      selectNodes.push(vg, ag);
    } else {
      [...current.videos, ...audios, ...current.images].forEach(resource => {
        const option = el('option', resource.label);
        option.value = resource.id;
        selectNodes.push(option);
      });
    }
    $('quality').replaceChildren(...selectNodes);
    qualityDetail();
    renderResources();
    $('result').hidden = false;
    const elapsed = ((performance.now() - started) / 1000).toFixed(2);
    status(`解析完成 · ${elapsed} 秒`);
    const summaryParts = [];
    if (current.videos.length) summaryParts.push(`${current.videos.length} 个视频档位`);
    if (audios.length) summaryParts.push(`${audios.length} 个纯音频`);
    if (current.images.length) summaryParts.push(`${current.images.length} 张图片`);
    showToast(`解析完成，共 ${summaryParts.join('、')}`);
    $('result').scrollIntoView({behavior: 'smooth', block: 'start'});
  } catch (error) {
    status(error.message, true);
    showToast(error.message);
  } finally {
    $('parse').disabled = false;
    $('refresh').disabled = false;
  }
}

async function addDownload(resources) {
  if (!current) return;
  const resultId = current.id;
  $('download').disabled = true;
  $('download-all').disabled = true;
  $('download-selected').disabled = true;
  let added = 0;
  try {
    for (const resource of resources) {
      await api('download', {result_id: resultId, resource_id: resource.id});
      added++;
    }
    const msg = `已添加 ${added} 个下载任务，文件将保存在本地目录`;
    status(msg);
    showToast(msg);
  } catch (error) {
    const msg = (added ? `已添加 ${added} 个任务。` : '') + error.message;
    status(msg, true);
    showToast(error.message);
  } finally {
    $('download').disabled = false;
    $('download-all').disabled = false;
    updateImageSelection();
    await loadJobs();
  }
}

function emptyState(title, text) {
  const box = el('div', undefined, 'empty-state');
  const icon = el('span', undefined, 'empty-icon');
  icon.append(svgIcon('download'));
  box.append(icon, el('h3', title), el('p', text));
  return box;
}

function jobRow(job) {
  const row = el('div', undefined, 'queue-row');
  const avatar = el('div', undefined, 'queue-avatar');
  if (job.state === 'completed') {
    avatar.classList.add('queue-avatar--done');
    avatar.append(svgIcon('check'));
  } else if (job.state === 'queued') {
    avatar.classList.add('queue-avatar--wait');
    avatar.append(svgIcon('clock'));
  } else if (job.state === 'failed' || job.state === 'cancelled') {
    avatar.classList.add('queue-avatar--error');
    avatar.append(svgIcon('error'));
  } else {
    avatar.classList.add('queue-avatar--downloading');
    avatar.append(svgIcon('download'));
  }

  const body = el('div');
  body.append(el('div', job.title, 'queue-title'));

  const actions = el('div', undefined, 'queue-actions');
  const labels = {queued: '等待下载', downloading: '正在下载', completed: '已保存', failed: '下载失败', cancelled: '已取消'};

  if (job.state === 'downloading') {
    const track = el('div', undefined, 'progress-track');
    const fill = el('div', undefined, 'progress-fill progress-fill--live');
    if (job.total > 0) {
      const pct = Math.min(100, Math.round((job.received / job.total) * 100));
      fill.style.width = pct + '%';
    } else {
      fill.classList.add('progress-fill--indeterminate');
    }
    track.append(fill);
    body.append(track);
  }

  const meta = el('div', undefined, 'queue-meta');
  if (job.state === 'completed') {
    meta.append(el('span', '已保存', 'status-tag status-tag--done'));
    if (job.verified_media?.width) {
      meta.append(el('span', `实测 ${job.verified_media.width} × ${job.verified_media.height}${job.verified_media.duration_seconds ? ' · ' + job.verified_media.duration_seconds + ' 秒' : ''}`));
    } else if (job.verified_media?.duration_seconds) {
      meta.append(el('span', `纯音频 · ${job.verified_media.duration_seconds} 秒`));
    }
    meta.append(el('span', `${job.filename} · ${bytes(job.received)} · ${new Date(job.created_at).toLocaleString('zh-CN')}`));
    const link = el('a', undefined, 'action-link-orange');
    link.href = '/api/files/' + encodeURIComponent(job.id);
    link.download = '';
    link.append(el('span', '另存一份'), svgIcon('arrow'));
    actions.append(link);
  } else if (job.state === 'downloading') {
    meta.append(el('span', '正在下载', 'status-tag status-tag--downloading'));
    meta.append(el('span', `${bytes(job.received)} / ${job.total ? bytes(job.total) : '未知大小'} · ${bytes(job.speed)}/s`));
  } else if (job.state === 'queued') {
    meta.append(el('span', '等待下载', 'status-tag status-tag--wait'));
    if (job.quality) meta.append(el('span', job.quality));
  } else {
    meta.append(el('span', labels[job.state] || job.state, 'status-tag status-tag--error'));
    if (job.error) meta.append(el('span', job.error, 'error-text'));
  }

  if (job.state === 'downloading' || job.state === 'queued') {
    const cancel = el('button', '取消', 'btn-text');
    cancel.type = 'button';
    cancel.addEventListener('click', async () => {
      try {
        await api('jobs/' + job.id + '/cancel', {});
        showToast('已取消下载任务');
        await loadJobs();
      } catch (e) {
        status(e.message, true);
      }
    });
    actions.append(cancel);
  }

  body.append(meta);
  row.append(avatar, body, actions);
  return row;
}

let jobsLoading = false;
async function loadJobs() {
  if (jobsLoading) return;
  jobsLoading = true;
  clearTimeout(pollTimer);
  try {
    const {items} = await api('jobs');
    const active = items.filter(j => ['queued', 'downloading'].includes(j.state)).length;
    $('job-count').textContent = active + ' 进行中';
    $('jobs').replaceChildren(...(items.length ? items.map(jobRow) : [emptyState('暂无下载任务', '解析视频或图集后，选择画质即可添加到队列')]));
    if (active) pollTimer = setTimeout(loadJobs, 1000);
  } catch (e) {
    status('任务状态读取失败：' + e.message, true);
    pollTimer = setTimeout(loadJobs, 5000);
  } finally {
    jobsLoading = false;
  }
}

function renderHistory() {
  const q = ($('history-search').value || '').trim().toLowerCase();
  const filtered = q
    ? historyItems.filter(item =>
        (item.title || '').toLowerCase().includes(q) ||
        (item.filename || '').toLowerCase().includes(q) ||
        (item.source_url || '').toLowerCase().includes(q))
    : historyItems;
  $('history-count').textContent = `共 ${filtered.length} 条本地记录`;
  $('history-list').replaceChildren(...(filtered.length
    ? filtered.map(jobRow)
    : [emptyState(q ? '没有匹配的记录' : '还没有保存记录', q ? '换个关键词试试' : '完成的下载会出现在这里')]));
}

async function loadHistory() {
  try {
    const {items} = await api('history');
    historyItems = items || [];
    renderHistory();
  } catch (e) {
    $('history-list').replaceChildren(el('p', e.message, 'error-text'));
  }
}

function setBadge(id, saved) {
  const node = $(id);
  node.textContent = saved ? '已保存' : '未设置';
  node.className = 'cookie-badge ' + (saved ? 'cookie-badge--saved' : 'cookie-badge--empty');
}

async function loadSettings() {
  settings = await api('settings');
  $('save-location').textContent = settings.resolved_download_dir;
  $('save-dir').value = settings.download_dir;
  $('user-agent').value = settings.user_agent;
  setBadge('cookie-state', settings.has_cookie);
  setBadge('weibo-cookie-state', settings.has_weibo_cookie);
  setBadge('instagram-cookie-state', settings.has_instagram_cookie);
  setBadge('youtube-cookie-state', settings.has_youtube_cookie);
  $('cookie').value = ''; $('clear-cookie').checked = false;
  $('weibo-cookie').value = ''; $('clear-weibo-cookie').checked = false;
  $('instagram-cookie').value = ''; $('clear-instagram-cookie').checked = false;
  $('youtube-cookie').value = ''; $('clear-youtube-cookie').checked = false;
}

function openSettingsModal() {
  $('settings-dialog').classList.add('is-open');
}

function closeSettingsModal() {
  $('settings-dialog').classList.remove('is-open');
  $('cookie').value = '';
  $('weibo-cookie').value = '';
  $('instagram-cookie').value = '';
  $('youtube-cookie').value = '';
}

// Navigation View Switching
const views = {parse: $('view-parse'), history: $('view-history'), about: $('view-about')};
document.querySelectorAll('[data-nav]').forEach(btn => btn.addEventListener('click', e => {
  e.preventDefault();
  const target = btn.getAttribute('data-nav');
  document.querySelectorAll('.nav-seg').forEach(seg => seg.classList.toggle('is-active', seg.getAttribute('data-nav') === target));
  Object.keys(views).forEach(key => views[key].classList.toggle('is-active', key === target));
  if (target === 'history') loadHistory();
  window.scrollTo({top: 0, behavior: 'smooth'});
}));

$('parse').addEventListener('click', () => parse());
$('refresh').addEventListener('click', () => parse(true));
$('share').addEventListener('keydown', event => {
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !$('parse').disabled) parse();
});
$('paste').addEventListener('click', async () => {
  try {
    const text = await navigator.clipboard.readText();
    if (text) {
      $('share').value = text;
      showToast('已从剪贴板粘贴链接');
    } else {
      showToast('剪贴板为空');
    }
    $('share').focus();
  } catch {
    status('无法访问剪贴板，请在输入框内按 Ctrl + V 粘贴。');
    $('share').focus();
  }
});
$('quality').addEventListener('change', qualityDetail);
$('cover').addEventListener('error', () => { $('cover-wrap').hidden = true; });
$('download').addEventListener('click', () => { const r = selected(); if (r) addDownload([r]); });
$('download-all').addEventListener('click', () => { if (current) addDownload(current.images); });
$('download-selected').addEventListener('click', () => {
  if (current) addDownload(current.images.filter(image => imageSelection.has(image.id)));
});
$('select-images').addEventListener('change', () => {
  imageSelection = new Set($('select-images').checked ? current.images.map(image => image.id) : []);
  $('image-grid').querySelectorAll('input[type=checkbox]').forEach(input => {
    input.checked = imageSelection.has(input.dataset.imageId);
  });
  updateImageSelection();
});
$('refresh-jobs').addEventListener('click', () => { loadJobs(); showToast('任务队列已刷新'); });
$('refresh-history').addEventListener('click', () => { loadHistory(); showToast('下载历史已刷新'); });
$('history-search').addEventListener('input', renderHistory);

$('settings').addEventListener('click', async () => {
  try {
    await loadSettings();
    $('settings-status').textContent = '';
    $('settings-status').classList.remove('is-error');
    openSettingsModal();
  } catch (e) {
    status(e.message, true);
  }
});
$('close-settings').addEventListener('click', closeSettingsModal);
$('cancel-settings').addEventListener('click', closeSettingsModal);
$('settings-dialog').addEventListener('click', e => {
  if (e.target === $('settings-dialog')) closeSettingsModal();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && $('settings-dialog').classList.contains('is-open')) closeSettingsModal();
});

$('settings-form').addEventListener('submit', async event => {
  event.preventDefault();
  const cookie = $('clear-cookie').checked ? '' : ($('cookie').value.trim() || null);
  const weibo_cookie = $('clear-weibo-cookie').checked ? '' : ($('weibo-cookie').value.trim() || null);
  const instagram_cookie = $('clear-instagram-cookie').checked ? '' : ($('instagram-cookie').value.trim() || null);
  const youtube_cookie = $('clear-youtube-cookie').checked ? '' : ($('youtube-cookie').value.trim() || null);
  try {
    await api('settings', {
      download_dir: $('save-dir').value.trim(),
      user_agent: $('user-agent').value.trim(),
      cookie, weibo_cookie, instagram_cookie, youtube_cookie
    }, 'PUT');
    await loadSettings();
    closeSettingsModal();
    current = null;
    $('result').hidden = true;
    status('设置已保存。请重新解析作品。');
    showToast('偏好设置已保存到本地');
  } catch (e) {
    $('settings-status').textContent = e.message;
    $('settings-status').classList.add('is-error');
  }
});

loadSettings().catch(e => status(e.message, true));
loadJobs();
