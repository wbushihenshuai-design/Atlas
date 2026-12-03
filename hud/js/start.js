'use strict';
/* boot */
setState('boot');
setTimeout(() => {
  if (state === 'boot') setState('idle');
  if (document.body.classList.contains('clean-hud')) return;
  const h = new Date().getHours(); const g = h < 5 ? '夜深了' : h < 11 ? '早上好' : h < 13 ? '中午好' : h < 18 ? '下午好' : '晚上好';
  const { cur, next } = schedInfo();
  const tail = cur >= 0 ? `现在是${SCHED[cur][2]}。` : next >= 0 ? `下一项是 ${SCHED[next][0]} 的${SCHED[next][2]}。` : '今天的安排都已经结束了。';
  const body = liveTasks && !total ? '今天还没有安排。' : `今天的任务完成了 ${done} 项，${tail}`;
  if (innerWidth <= 900) {
    openTalk(); typeOut('jarvis', `${g}${window.JV_NAME ? '，' + window.JV_NAME : ''}。点右下角话筒即可开启持续监听，直接跟我连续对话。`, 36, () => scheduleClose(4500));
  } else {
    openTalk(); typeOut('jarvis', `${g}${window.JV_NAME ? '，' + window.JV_NAME : ''}。${body}说 “Hey Jarvis” 就可以跟我说话，也可以在下面打字。`, 40, () => scheduleClose(5000));
  }
}, typeof window.HUD_BOOT_MS === 'number' ? window.HUD_BOOT_MS : 1800);
