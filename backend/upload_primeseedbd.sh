#!/bin/bash
# ──────────────────────────────────────────────────────
#  Prime Seed BD — Upload 10 posts with linked images
#  Run AFTER redeploying the updated apps_script.js
#
#  Usage:
#    cd backend
#    source venv/bin/activate
#    bash upload_primeseedbd.sh
# ──────────────────────────────────────────────────────

SCRIPT_URL="https://script.google.com/macros/s/AKfycbw9EurkCdMnqOBd-nmYJYjVtxcZlb2I-LJJVZq_pnAH9eOPTTJVkd1ckRRkB-BFTybb/exec"

echo "Clearing old posts..."
curl -sL "$SCRIPT_URL?action=clear"
echo ""

# Post 1 — image: 01.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=সকালে তাড়াহুড়োর মাঝেও এমন একটা ফুল চোখে পড়লে মনটা কেমন শান্ত হয়ে যায়, তাই না? 🌼

আজ আপনার সকালটা কেমন কাটছে?" \
  --data-urlencode "image=01.jpg"
echo "  ✅ Post 1 + 01.jpg"

# Post 2 — image: 02.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=ছবির এই ফুলটা দেখলে আমার বারবার মনে হয়, প্রকৃতি কত যত্ন করে রং বেছে নেয়! 🌸

আপনার বাগানে এমন কোন রঙের ফুল সবচেয়ে বেশি আছে?" \
  --data-urlencode "image=02.jpg"
echo "  ✅ Post 2 + 02.jpg"

# Post 3 — image: 03.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=গাছে নতুন পাতা বের হতে দেখলে যে ভালো লাগাটা হয়, সেটা বাগান করেন যারা, তারাই সবচেয়ে ভালো বোঝেন। 💚

আজ আপনার কোন গাছে নতুন পাতা এসেছে?" \
  --data-urlencode "image=03.jpg"
echo "  ✅ Post 3 + 03.jpg"

# Post 4 — image: 04.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=বড় বাগান না থাকলেও মন চাইলে বারান্দার এক কোণেই একটু সবুজ রাখা যায়। কয়েকটা টব, একটু সময়, আর নিয়মিত যত্ন।

আপনার গাছগুলো কোথায় থাকে, ছাদে নাকি বারান্দায়?" \
  --data-urlencode "image=04.jpg"
echo "  ✅ Post 4 + 04.jpg"

# Post 5 — image: 05.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=ধরুন, আজই নতুন একটা গাছ লাগাবেন। কোনটা বেছে নেবেন?

🌹 গোলাপ, 🌺 জবা, নাকি 🌼 গাঁদা?

আপনার পছন্দটা বলুন।" \
  --data-urlencode "image=05.jpg"
echo "  ✅ Post 5 + 05.jpg"

# Post 6 — image: 06.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=দিনটা শুরু করার আগে গাছগুলোর পাশে একটু দাঁড়ান। পাতায় জমে থাকা শিশির আর সকালের আলো, মন ভালো করার জন্য কখনো কখনো এটুকুই যথেষ্ট। 💚

আপনি কি সকালে গাছে সময় দেন?" \
  --data-urlencode "image=06.jpg"
echo "  ✅ Post 6 + 06.jpg"

# Post 7 — image: 07.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=কিছু ফুল খুব উজ্জ্বল, কিছু ফুল খুব সাধারণ। তবু প্রিয় ফুলের জায়গাটা আলাদা।

আপনার ছোটবেলার সবচেয়ে প্রিয় ফুল কোনটি ছিল? এখনও কি সেই ফুল ভালো লাগে?" \
  --data-urlencode "image=07.jpg"
echo "  ✅ Post 7 + 07.jpg"

# Post 8 — image: 08.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=প্রতিদিন একই নিয়মে পানি দিলেই সব গাছ ভালো থাকে না। আঙুল দিয়ে মাটির ওপরের অংশটা ছুঁয়ে দেখুন। শুকনো লাগলে প্রয়োজন বুঝে পানি দিন। টবের পানি বের হওয়ার পথও খোলা রাখুন।" \
  --data-urlencode "image=08.jpg"
echo "  ✅ Post 8 + 08.jpg"

# Post 9 — image: 09.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=আজ যে বীজটা মাটিতে রাখছেন, কিছুদিন পর সেটাই নতুন পাতায় ভরে উঠতে পারে। বাগান আসলে অপেক্ষা করতে শেখায়। 🌱" \
  --data-urlencode "image=09.jpg"
echo "  ✅ Post 9 + 09.jpg"

# Post 10 — image: 10.jpg
curl -sL -G "$SCRIPT_URL" \
  --data-urlencode "action=add" \
  --data-urlencode "post=মনে আছে, প্রথম কোন গাছটা নিজের হাতে লাগিয়েছিলেন? গাছটা এখনও আছে, নাকি স্মৃতি হয়ে গেছে?

গল্পটা শুনতে ইচ্ছে করছে।" \
  --data-urlencode "image=10.jpg"
echo "  ✅ Post 10 + 10.jpg"

echo ""
echo "✅ All 10 posts uploaded with image links!"
echo "Verify: curl -s '$SCRIPT_URL?action=list'"