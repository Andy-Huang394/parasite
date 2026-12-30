// Retired history commands must not fall through to chat or a desktop tool.
export function bindVisualMemory(reveal) {
  const answer = document.getElementById('visual-memory-answer');
  function reset() {
    answer.hidden = true;
    answer.textContent = '';
  }
  return {
    reset,
    followUp(e, text) {
      if (!text.startsWith('/刚才') && !/^刚才画面有什么变化[？?]?$/.test(text)) return false;
      if (e.isTrusted) {
        reveal();
        answer.hidden = false;
        answer.textContent = '没有可用的隔离窗口来源，未保留画面、重新看屏或发送请求。';
      }
      return true;
    },
  };
}
