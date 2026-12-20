// Multi-Tenant Post Queue Apps Script v2 - per-post media linking (image OR video)
// Column A = post text, Column B = media filename (e.g. "01.jpg" image OR "reel.mp4" video)
// Column C = AI_Made? ("yes" or blank = AI-generated [flagged on each platform];
//            "no" = not AI-generated, no AI-disclosure flag sent)
// Endpoints (all GET):
//   ?action=add&post=...&image=01.jpg&ai=yes  -> append post with linked media + AI flag
//   ?action=list                        -> list all queued posts
//   ?action=clear                       -> delete all queued posts
//   ?                                    -> pop next post + media, delete row
//                                        returns {post, image, ai_generated} for images OR
//                                        {post, video, ai_generated} for videos (by extension)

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

