// Multi-Tenant Post Queue Apps Script v2 - per-post media linking (image OR video)
// Column A = post text, Column B = media filename (e.g. "01.jpg" image OR "reel.mp4" video)
// Column C = AI_Made? ("yes" or blank = AI-generated [flagged on each platform];
//            "no" = not AI-generated, no AI-disclosure flag sent)
// Column D = First_Comment (optional): the bot posts it as the page's own first
//            comment on Facebook and Instagram. Sent as `comment` on add.
// Column E = Thumbnail (optional, videos only): an image file name in the Drive
//            folder. The bot uses it as the cover on Facebook, Instagram and
//            YouTube. Sent as `thumb` on add; returned as `thumbnail` (a link).
// Endpoints:
//   GET  ?action=add&post=...&image=01.jpg&ai=yes&comment=...&thumb=cover.jpg
//                                            -> append post (comment, thumb optional)
//   GET  ?action=list                        -> list all queued posts
//   GET  ?action=clear                       -> delete all queued posts
//   GET  ?                                    -> pop next post + media, delete row
//                                        returns {post, image, ai_generated} for images OR
//                                        {post, video, ai_generated} for videos (by extension)
//   POST urlencoded form fields               -> upload a media file into the Drive folder;
//                                        if a `post` field is also sent, queue it in the same
//                                        request (upload + queue atomically). Replaces any
//                                        same-name file and sets "anyone with link" sharing so
//                                        the bot can fetch the media.
//     fields: file_b64=<base64 file bytes> (required), post=<caption> (optional),
//             ai=<yes|no> (optional, default yes), name=<filename>, mime=<type>
//     -> {status:'added'|'uploaded'|'error', name, id, url}
//   POST action=add&post=...&image=<file or https link>&ai=..&queue=morning
//                                         -> queue only, no upload
//     Morning video (daily-calendar service) adds two optional fields:
//       queue=morning          -> the row goes to the "Morning" tab, not the
//                                 normal queue
//       folder=Daily Morning   -> the file is saved in that subfolder
//   GET  ?action=morning                     -> return TODAY's row from the
//                                        "Morning" tab (BD date from the file
//                                        name morning_YYYY-MM-DD.mp4) without
//                                        removing it; rows of earlier days or
//                                        without a date are dropped, and
//                                        morning videos older than 14 days
//                                        are trashed
//   GET  ?action=morning_done&name=<file>    -> remove that row once posted
//   GET  ?action=list&queue=morning          -> list the Morning tab
//   GET  ?action=clips                       -> {tree: {"common/birds": [{id,name}], ...}}
//                                        video files of the clip library
//                                        (CLIPS_FOLDER_ID), cached 6 h
// The normal queue is always the FIRST tab; keep "Morning" after it.

var FOLDER_ID = '1EoF0dEYPL6prxpLMW6bB5SCY_4-0Mtvs';
var MORNING_TAB = 'Morning';
// B-roll library of the morning video (brand Drive, shared "anyone with link"
// as viewer). action=clips lists only this folder — no folder id is taken
// from the request.
var CLIPS_FOLDER_ID = '1FROIHy_5kj74TyyZi1-aRK2qFbOXfK9s';
var MORNING_KEEP_DAYS = 14;

var IMAGE_EXTS = ['jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp'];
var VIDEO_EXTS = ['mp4', 'mov', 'webm', 'mkv', 'avi', 'm4v'];

function fileExt(name) {
  if (!name) return '';
  var i = name.lastIndexOf('.');
  return i >= 0 ? name.slice(i + 1).toLowerCase() : '';
}
function isVideoName(name) { return VIDEO_EXTS.indexOf(fileExt(name)) >= 0; }
function isImageName(name) { return IMAGE_EXTS.indexOf(fileExt(name)) >= 0; }
function driveDownloadUrl(file) {
  return 'https://drive.google.com/uc?export=download&id=' + file.getId();
}

// Run this ONCE from the Apps Script editor (▶ Run -> authDrive) to force the
// authorization dialog to include the Google Drive scope (needed by doPost
// uploads). Grant "Drive" permission when prompted. Safe to leave here.
function authDrive() {
  var f = DriveApp.getFolderById(FOLDER_ID);
  return f.getName();
}


function doGet(e) {
  ensureHeaders();
  var action = e.parameter.action;
  var result;

  if (action === 'add') {
    result = addPost(e.parameter.post, e.parameter.image, e.parameter.ai, null, e.parameter.comment,
                     e.parameter.thumb);
  } else if (action === 'morning') {
    result = peekMorningPost();
  } else if (action === 'clips') {
    result = listClipTree();
  } else if (action === 'morning_done') {
    result = ackMorningPost(e.parameter.name);
  } else if (action === 'list') {
    result = listPosts(e.parameter.queue);
  } else if (action === 'clear') {
    result = clearQueue();
  } else {
    result = popNextPost();
  }

  return ContentService
    .createTextOutput(JSON.stringify(result))
    .setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  // Upload a media file into the Drive folder. Expects urlencoded form fields
  // (see header). If `post` is also supplied, the post is queued in the same
  // request so callers can upload + queue with a single POST.
  ensureHeaders();
  try {
    var p = (e && e.parameter) ? e.parameter : {};
    if (!p.file_b64 && p.action === 'add') {
      // Queue only, no upload: image = a Drive file name or a public https
      // link (the morning video is served by the daily-calendar service).
      return jsonOut(addPost(String(p.post || ''), String(p.image || ''),
                             p.ai, p.queue, p.comment, p.thumb));
    }
    if (!p.file_b64) {
      return jsonOut({ status: 'error', message: 'Missing file_b64 form field.', receivedKeys: Object.keys(p) });
    }
    var name = String(p.name || '').trim() || 'upload';
    var mime = String(p.mime || '').trim() || 'application/octet-stream';
    var blob = Utilities.newBlob(Utilities.base64Decode(String(p.file_b64)), mime, name);
    var folder = DriveApp.getFolderById(FOLDER_ID);
    if (p.folder) {
      folder = getOrCreateSubfolder(folder, String(p.folder));
    }
    // Replace any same-name file in the folder to avoid duplicates.
    var existing = folder.getFilesByName(name);
    while (existing.hasNext()) {
      existing.next().setTrashed(true);
    }
    var file = folder.createFile(blob);
    // Bot fetches media via the public download URL, so expose it anyone-with-link.
    try {
      file.setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);
    } catch (shErr) {
      // Sharing calls can fail on some shared-drive setups; the folder's own
      // anyone-with-link sharing usually covers the bot already.
    }
    var result = { status: 'uploaded', name: file.getName(), id: file.getId(), url: driveDownloadUrl(file) };
    if (p.post) {
      var aiVal = (p.ai === undefined || p.ai === null || p.ai === '') ? 'yes' : String(p.ai);
      var addRes = addPost(String(p.post), file.getName(), aiVal, p.queue, p.comment, p.thumb);
      if (addRes && addRes.status === 'added') {
        result.status = 'added';
      } else {
        result.addError = addRes;
      }
    }
    return jsonOut(result);
  } catch (err) {
    return jsonOut({ status: 'error', message: String(err) });
  }
}

function jsonOut(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function getSheet(queue) {
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  if (queue === 'morning') {
    var tab = ss.getSheetByName(MORNING_TAB);
    if (!tab) {
      // Added at the end so the normal queue stays the first tab.
      tab = ss.insertSheet(MORNING_TAB, ss.getSheets().length);
      tab.getRange(1, 1, 1, 3).setValues([['Post', 'Image', 'AI_Made?']]);
    }
    return tab;
  }
  return ss.getSheets()[0];
}

function getOrCreateSubfolder(parent, name) {
  var it = parent.getFoldersByName(name);
  return it.hasNext() ? it.next() : parent.createFolder(name);
}

function ensureHeaders() {
  var sheet = getSheet();
  var lastCol = sheet.getLastColumn();
  var readCols = Math.max(5, lastCol);
  var row1 = sheet.getRange(1, 1, 1, readCols).getValues()[0];
  if (row1[0] === 'Post' && row1[1] === 'Image') {
    // Header row exists — just add any missing headers.
    if (row1[2] !== 'AI_Made?') {
      sheet.getRange(1, 3, 1, 1).setValue('AI_Made?');
    }
    if (row1[3] !== 'First_Comment') {
      sheet.getRange(1, 4, 1, 1).setValue('First_Comment');
    }
    if (row1[4] !== 'Thumbnail') {
      sheet.getRange(1, 5, 1, 1).setValue('Thumbnail');
    }
  } else {
    // No proper header — insert one with all 5 columns.
    sheet.insertRowBefore(1);
    sheet.getRange(1, 1, 1, 5).setValues([['Post', 'Image', 'AI_Made?', 'First_Comment', 'Thumbnail']]);
  }
}

// comment (optional) = column D, posted by the bot as the first comment.
// thumb (optional) = column E, an image file name used as the video's cover.
function addPost(post, image, ai, queue, comment, thumb) {
  if (!post) return { status: 'error', message: 'Missing post param' };
  var sheet = getSheet(queue);
  var aiVal = (ai === undefined || ai === null || ai === '') ? 'yes' : ai;
  // Leading ' keeps the comment as plain text ("017..." stays, "=..." is no formula).
  sheet.appendRow([post, image || '', aiVal, comment ? "'" + String(comment) : '',
                   thumb ? String(thumb) : '']);
  return { status: 'added' };
}

function listPosts(queue) {
  var sheet = getSheet(queue);
  var lastRow = sheet.getLastRow();
  if (lastRow < 2) return { posts: [] };
  var readCols = Math.max(5, sheet.getLastColumn());
  var values = sheet.getRange(2, 1, lastRow - 1, readCols).getValues();
  var posts = [];
  for (var i = 0; i < values.length; i++) {
    if (values[i][0] !== '' && values[i][0] !== null) {
      var aiCell = (values[i][2] || '').toString().trim().toLowerCase();
      posts.push({ post: values[i][0], image: values[i][1] || '', ai_generated: aiCell !== 'no',
                   first_comment: (values[i][3] || '').toString(),
                   thumbnail: (values[i][4] || '').toString() });
    }
  }
  return { posts: posts };
}

function clearQueue() {
  var sheet = getSheet();
  var lastRow = sheet.getLastRow();
  if (lastRow < 2) return { deleted: 0 };
  var count = lastRow - 1;
  sheet.deleteRows(2, count);
  return { deleted: count };
}

function popNextPost() {
  var sheet = getSheet();
  var lastRow = sheet.getLastRow();
  if (lastRow < 2) return { post: null, image: null, ai_generated: true };

  var readCols = Math.max(5, sheet.getLastColumn());
  var row = sheet.getRange(2, 1, 1, readCols).getValues()[0];
  var post = row[0];
  var imageName = row[1] || '';
  var aiCell = (row[2] || '').toString().trim().toLowerCase();
  var ai_generated = aiCell !== 'no';  // blank / "yes" / anything else => AI-generated
  var first_comment = (row[3] || '').toString().trim();  // optional, column D
  var thumbName = (row[4] || '').toString().trim();      // optional, column E
  sheet.deleteRow(2);

  if (!post) return { post: null, image: null, ai_generated: true };

  // Resolve the linked media file (image or video, by extension). Videos are
  // only served when explicitly named in column B — the random fallback below
  // stays image-only so a stray reel is never posted as a random image.
  // Subfolders are searched too.
  var mediaUrl = null;
  if (imageName) {
    mediaUrl = getFileUrlByName(imageName);
  }
  if (mediaUrl && isVideoName(imageName)) {
    var thumbUrl = (thumbName && isImageName(thumbName)) ? getFileUrlByName(thumbName) : null;
    return { post: post, video: mediaUrl, image: null, ai_generated: ai_generated,
             first_comment: first_comment, thumbnail: thumbUrl };
  }
  if (!mediaUrl) {
    mediaUrl = getRandomImage();
  }
  return { post: post, image: mediaUrl, video: null, ai_generated: ai_generated,
           first_comment: first_comment };
}

function peekMorningPost() {
  var none = { post: null, image: null, video: null, ai_generated: true };
  var sheet = getSheet('morning');
  var today = Utilities.formatDate(new Date(), 'Asia/Dhaka', 'yyyy-MM-dd');
  trashOldMorningVideos();

  var lastRow = sheet.getLastRow();
  if (lastRow < 2) return none;
  var values = sheet.getRange(2, 1, lastRow - 1, 3).getValues();
  var found = null, url = null;
  // Walk bottom-up so deleting rows does not shift the ones still to check.
  for (var i = values.length - 1; i >= 0; i--) {
    var name = String(values[i][1] || '');
    var m = name.match(/(\d{4}-\d{2}-\d{2})/);
    if (!m || m[1] < today) {
      sheet.deleteRow(i + 2);   // missed day or undated: never post it
      continue;
    }
    if (m[1] === today && !found && values[i][0]) {
      var u = /^https?:\/\//.test(name) ? name : getMorningFileUrl(name);
      if (u) { found = values[i]; url = u; }
    }
  }
  if (!found) return none;
  var aiCell = (found[2] || '').toString().trim().toLowerCase();
  return { post: found[0], video: url, image: null, name: String(found[1]),
           ai_generated: aiCell !== 'no' };
}

function ackMorningPost(name) {
  if (!name) return { status: 'error', message: 'Missing name' };
  var sheet = getSheet('morning');
  var lastRow = sheet.getLastRow();
  var removed = 0;
  if (lastRow >= 2) {
    var values = sheet.getRange(2, 2, lastRow - 1, 1).getValues();
    for (var i = values.length - 1; i >= 0; i--) {
      if (String(values[i][0]) === String(name)) {
        sheet.deleteRow(i + 2);
        removed++;
      }
    }
  }
  return { status: 'done', removed: removed };
}

function getMorningFileUrl(name) {
  try {
    var it = DriveApp.getFolderById(FOLDER_ID).getFoldersByName('Daily Morning');
    if (!it.hasNext()) return null;
    var files = it.next().getFilesByName(name);
    return files.hasNext() ? driveDownloadUrl(files.next()) : null;
  } catch (e) {
    return null;
  }
}

function listClipTree() {
  var cache = CacheService.getScriptCache();
  var hit = cache.get('clip_tree');
  if (hit) return JSON.parse(hit);
  var tree = {};
  function walk(folder, rel, depth) {
    var files = folder.getFiles();
    while (files.hasNext()) {
      var f = files.next();
      if (isVideoName(f.getName())) {
        (tree[rel] = tree[rel] || []).push({ id: f.getId(), name: f.getName() });
      }
    }
    if (depth >= 3) return;
    var subs = folder.getFolders();
    while (subs.hasNext()) {
      var sub = subs.next();
      walk(sub, rel ? rel + '/' + sub.getName() : sub.getName(), depth + 1);
    }
  }
  try {
    walk(DriveApp.getFolderById(CLIPS_FOLDER_ID), '', 0);
  } catch (e) {
    return { tree: {}, error: String(e) };
  }
  var result = { tree: tree };
  try { cache.put('clip_tree', JSON.stringify(result), 21600); } catch (e) {}
  return result;
}

function trashOldMorningVideos() {
  try {
    var it = DriveApp.getFolderById(FOLDER_ID).getFoldersByName('Daily Morning');
    if (!it.hasNext()) return;
    var cutoff = new Date(Date.now() - MORNING_KEEP_DAYS * 24 * 3600 * 1000);
    var files = it.next().getFiles();
    while (files.hasNext()) {
      var f = files.next();
      if (f.getDateCreated() < cutoff) f.setTrashed(true);
    }
  } catch (e) {
    // Cleanup is best-effort; never block the morning post.
  }
}

function getFileUrlByName(filename) {
  if (!FOLDER_ID || !filename) return null;
  try {
    var folder = DriveApp.getFolderById(FOLDER_ID);
    var files = folder.getFilesByName(filename);
    if (files.hasNext()) {
      return driveDownloadUrl(files.next());
    }
    var subfolders = folder.getFolders();
    while (subfolders.hasNext()) {
      var sub = subfolders.next();
      var subFiles = sub.getFilesByName(filename);
      if (subFiles.hasNext()) {
        return driveDownloadUrl(subFiles.next());
      }
    }
    return null;
  } catch (e) {
    return null;
  }
}

function getRandomImage() {
  if (!FOLDER_ID) return null;
  try {
    var root = DriveApp.getFolderById(FOLDER_ID);

    var subfolders = [];
    var folderIter = root.getFolders();
    while (folderIter.hasNext()) {
      subfolders.push(folderIter.next());
    }
    var sourceFolder = subfolders.length > 0
      ? subfolders[Math.floor(Math.random() * subfolders.length)]
      : root;

    var files = sourceFolder.getFiles();
    var imageFiles = [];
    while (files.hasNext()) {
      var f = files.next();
      if (isImageName(f.getName())) imageFiles.push(f);
    }
    if (imageFiles.length === 0) return null;

    return driveDownloadUrl(imageFiles[Math.floor(Math.random() * imageFiles.length)]);
  } catch (e) {
    return null;
  }
}

