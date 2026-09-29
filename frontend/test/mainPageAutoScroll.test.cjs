const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../src/pages/MainPage.tsx'), 'utf8');

function testScrollPositionOwnsFollowState() {
  assert.match(
    source,
    /const autoScrollRef = useRef\(true\);/,
    'MainPage should keep one mutable bottom-follow state',
  );
  assert.match(
    source,
    /const handleScroll = useCallback\(\(\) => \{[\s\S]*?autoScrollRef\.current = isAtBottom\(\);/,
    'Every scroll should leave or restore bottom-follow mode from the actual position',
  );
  assert.doesNotMatch(
    source,
    /shouldAutoScroll|userScrollingRef|programmaticScrollRef|scrollEndTimeoutRef/,
    'Competing scroll mode flags should not return',
  );
}

function testStreamingAndSendingFollowBottom() {
  assert.match(source, /followOutput={autoScrollRef\.current}/, '主页面把当前跟随状态交给虚拟列表');
  const list = fs.readFileSync(path.join(__dirname, '../src/components/transcript/TranscriptList.tsx'), 'utf8');
  assert.match(list, /if \(followOutput\) virtuoso\.current\?\.autoscrollToBottom\(\)/, '已挂载尾项增长时继续跟随');
  assert.match(list, /\[items, followOutput, bottomPadding\]/, '流式更新和输入框高度变化都参与跟随');
  assert.match(
    source,
    /const handleSend = async \([\s\S]*?if \(!val\.trim\(\)\) return;\s*autoScrollRef\.current = true;\s*requestAnimationFrame\(scrollToBottom\);/,
    'Sending a message should restore bottom-follow mode and request a scroll',
  );
  assert.match(source, /scrollToAnchor\(anchor\)/, '恢复历史位置使用消息锚点');
  assert.match(source, /prependAnchorRef\.current = historyListRef\.current\?\.getAnchor\(\)/, '补页前保存可见锚点');

}

testScrollPositionOwnsFollowState();
testStreamingAndSendingFollowBottom();
