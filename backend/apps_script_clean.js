// Multi-Tenant Post Queue Apps Script v2 - per-post image linking
// Column A = post text, Column B = image filename (e.g. "01.jpg")
// Endpoints (all GET):
//   ?action=add&post=...&image=01.jpg  -> append post with linked image
//   ?action=list                        -> list all queued posts
//   ?action=clear                       -> delete all queued posts
//   ?                                   -> pop next post + image, delete row

var FOLDER_ID = '1EoF0dEYPL6prxpLMW6bB5SCY_4-0Mtvs';

function doGet(e) {
  ensureHeaders();
  var action = e.parameter.action;
  var result;

  if (action === 'add') {
    result = addPost(e.parameter.post, e.parameter.image);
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
  var row1 = sheet.getRange(1, 1, 1, 2).getValues()[0];
  if (row1[0] !== 'Post' || row1[1] !== 'Image') {
    sheet.insertRowBefore(1);
    sheet.getRange(1, 1, 1, 2).setValues([['Post', 'Image']]);
  }
}

function addPost(post, image) {
  if (!post) return { status: 'error', message: 'Missing post param' };
  var sheet = getSheet();
  sheet.appendRow([post, image || '']);
  return { status: 'added' };
}

function listPosts() {
  var sheet = getSheet();
  var lastRow = sheet.getLastRow();
  if (lastRow < 2) return { posts: [] };
  var values = sheet.getRange(2, 1, lastRow - 1, 2).getValues();
  var posts = [];
  for (var i = 0; i < values.length; i++) {
    if (values[i][0] !== '' && values[i][0] !== null) {
      posts.push({ post: values[i][0], image: values[i][1] || '' });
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
  if (lastRow < 2) return { post: null, image: null };

  var row = sheet.getRange(2, 1, 1, 2).getValues()[0];
  var post = row[0];
  var imageName = row[1] || '';
  sheet.deleteRow(2);

  if (!post) return { post: null, image: null };

  var imageUrl = null;
  if (imageName) {
    imageUrl = getImageByName(imageName);
  }
  if (!imageUrl) {
    imageUrl = getRandomImage();
  }

  return { post: post, image: imageUrl };
}

function getImageByName(filename) {
  if (!FOLDER_ID || !filename) return null;
  try {
    var folder = DriveApp.getFolderById(FOLDER_ID);
    var files = folder.getFilesByName(filename);
    if (files.hasNext()) {
      var file = files.next();
      return 'https://drive.google.com/uc?export=download&id=' + file.getId();
    }
    var subfolders = folder.getFolders();
    while (subfolders.hasNext()) {
      var sub = subfolders.next();
      var subFiles = sub.getFilesByName(filename);
      if (subFiles.hasNext()) {
        var f = subFiles.next();
        return 'https://drive.google.com/uc?export=download&id=' + f.getId();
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
    var fileIds = [];
    while (files.hasNext()) {
      fileIds.push(files.next().getId());
    }
    if (fileIds.length === 0) return null;

    var fileId = fileIds[Math.floor(Math.random() * fileIds.length)];
    return 'https://drive.google.com/uc?export=download&id=' + fileId;
  } catch (e) {
    return null;
  }
}

