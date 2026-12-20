// Multi-Tenant Post Queue Apps Script v2 - per-post media linking (image OR video)
// Column A = post text, Column B = media filename (e.g. "01.jpg" image OR "reel.mp4" video)
// Column C = AI_Made? ("yes" or blank = AI-generated [flagged on each platform];
//            "no" = not AI-generated, no AI-disclosure flag sent)
// Endpoints:
//   GET  ?action=add&post=...&image=01.jpg&ai=yes  -> append post with linked media + AI flag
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

var FOLDER_ID = '1EoF0dEYPL6prxpLMW6bB5SCY_4-0Mtvs';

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
    result = addPost(e.parameter.post, e.parameter.image, e.parameter.ai);
  } else if (action === 'list') {
    result = listPosts();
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
    if (!p.file_b64) {
      return jsonOut({ status: 'error', message: 'Missing file_b64 form field.', receivedKeys: Object.keys(p) });
    }
    var name = String(p.name || '').trim() || 'upload';
    var mime = String(p.mime || '').trim() || 'application/octet-stream';
    var blob = Utilities.newBlob(Utilities.base64Decode(String(p.file_b64)), mime, name);
    var folder = DriveApp.getFolderById(FOLDER_ID);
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
      var addRes = addPost(String(p.post), file.getName(), aiVal);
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

function getSheet() {
  return SpreadsheetApp.getActiveSpreadsheet().getSheets()[0];
}

function ensureHeaders() {
  var sheet = getSheet();
  var lastCol = sheet.getLastColumn();
  var readCols = Math.max(3, lastCol);
  var row1 = sheet.getRange(1, 1, 1, readCols).getValues()[0];
  if (row1[0] === 'Post' && row1[1] === 'Image') {
    // Header row exists — just add the AI_Made? header if it's missing.
    if (row1[2] !== 'AI_Made?') {
      sheet.getRange(1, 3, 1, 1).setValue('AI_Made?');
    }
  } else {
    // No proper header — insert one with all 3 columns.
    sheet.insertRowBefore(1);
    sheet.getRange(1, 1, 1, 3).setValues([['Post', 'Image', 'AI_Made?']]);
  }
}

function addPost(post, image, ai) {
  if (!post) return { status: 'error', message: 'Missing post param' };
  var sheet = getSheet();
  var aiVal = (ai === undefined || ai === null || ai === '') ? 'yes' : ai;
  sheet.appendRow([post, image || '', aiVal]);
  return { status: 'added' };
}

function listPosts() {
  var sheet = getSheet();
  var lastRow = sheet.getLastRow();
  if (lastRow < 2) return { posts: [] };
  var readCols = Math.max(3, sheet.getLastColumn());
  var values = sheet.getRange(2, 1, lastRow - 1, readCols).getValues();
  var posts = [];
  for (var i = 0; i < values.length; i++) {
    if (values[i][0] !== '' && values[i][0] !== null) {
      var aiCell = (values[i][2] || '').toString().trim().toLowerCase();
      posts.push({ post: values[i][0], image: values[i][1] || '', ai_generated: aiCell !== 'no' });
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

  var readCols = Math.max(3, sheet.getLastColumn());
  var row = sheet.getRange(2, 1, 1, readCols).getValues()[0];
  var post = row[0];
  var imageName = row[1] || '';
  var aiCell = (row[2] || '').toString().trim().toLowerCase();
  var ai_generated = aiCell !== 'no';  // blank / "yes" / anything else => AI-generated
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
    return { post: post, video: mediaUrl, image: null, ai_generated: ai_generated };
  }
  if (!mediaUrl) {
    mediaUrl = getRandomImage();
  }
  return { post: post, image: mediaUrl, video: null, ai_generated: ai_generated };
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

