#!/bin/bash
# ──────────────────────────────────────────────────────
#  Rename the 10 downloaded images in ~/Downloads to
#  01.jpg, 02.jpg, ..., 10.jpg (sorted by modification time)
#
#  Usage:
#    bash /data/code/fb-page-automation/backend/rename_images.sh
# ──────────────────────────────────────────────────────

DOWNLOADS="$HOME/Downloads"
OUT_DIR="/data/code/fb-page-automation/backend/images_primeseedbd"

mkdir -p "$OUT_DIR"

# Find image files, sort by modification time (oldest first = serial download order)
echo "Finding downloaded images in $DOWNLOADS ..."
mapfile -t FILES < <(find "$DOWNLOADS" -maxdepth 1 -type f \( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' -o -iname '*.webp' \) -printf '%T@ %p\n' 2>/dev/null | sort -n | cut -d' ' -f2-)

COUNT=${#FILES[@]}
echo "Found $COUNT image(s):"
for f in "${FILES[@]}"; do
  echo "  $(basename "$f")"
done
echo ""

if [ "$COUNT" -eq 0 ]; then
  echo "❌ No images found in $DOWNLOADS"
  exit 1
fi

# Take only the first 10 (in case there are more)
NUM=1
for f in "${FILES[@]}"; do
  if [ "$NUM" -gt 10 ]; then
    break
  fi
  NEWNAME=$(printf "%02d.jpg" "$NUM")
  cp "$f" "$OUT_DIR/$NEWNAME"
  echo "  ✅ $(basename "$f") → $NEWNAME"
  NUM=$((NUM + 1))
done

echo ""
echo "✅ Done! $((NUM - 1)) images copied to:"
echo "   $OUT_DIR/"
echo ""
echo "Files:"
ls -la "$OUT_DIR/"
echo ""
echo "Now upload these to your Google Drive folder (the one in FOLDER_ID)"
echo "and redeploy the Apps Script, then run:"
echo "  bash /data/code/fb-page-automation/backend/upload_primeseedbd.sh"