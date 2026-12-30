import { existsSync, realpathSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

// The browser owns media only. The Nemo daemon exchanges SDP and controls the
// existing Codex thread over this child's private stdin/stdout pipes.
const send = value => console.log(JSON.stringify(value));
const larkMeeting = /^https:\/\/vc(?:-[a-z0-9]+)?\.(?:larksuite\.com|feishu\.cn)\//i;

export function installMeetingMedia() {
  if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) return;
  const Peer = window.RTCPeerConnection;
  const hardwareMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  const meetingPeers = new Set();
  const sources = new Map();
  let audio;
  let microphone;
  let camera;
  let activity = 'connecting';
  let resumeListening;
  let realtime;
  let lastMeetingAudio;
  const captions = {
    connecting: '正在连接',
    listening: '正在听',
    thinking: '正在处理',
    reading: '正在读取文件',
    searching: '正在查资料',
    editing: '正在修改文件',
    testing: '正在跑测试',
    running: '正在执行命令',
    'using-tool': '正在使用工具',
    completed: '已完成',
    failed: '任务未完成',
  };

  function getCamera() {
    if (camera) return camera;
    const canvas = document.createElement('canvas');
    canvas.width = 640;
    canvas.height = 360;
    const context = canvas.getContext('2d');
    const [track] = canvas.captureStream(5).getVideoTracks();
    const draw = () => {
      const accent = activity === 'failed' ? '#fda4af' :
        activity === 'listening' || activity === 'completed' ? '#5eead4' : '#93c5fd';
      context.fillStyle = '#101a2b';
      context.fillRect(0, 0, canvas.width, canvas.height);
      context.fillStyle = accent;
      context.fillRect(48, 92, 36, 4);
      context.font = '600 26px system-ui, sans-serif';
      context.fillText('Nemo', 48, 139);
      context.fillStyle = '#f8fafc';
      context.font = '600 55px system-ui, "PingFang SC", "Noto Sans CJK SC", sans-serif';
      context.fillText(captions[activity], 48, 224, canvas.width - 96);
    };
    draw();
    // Supply new frames when a camera sender or a viewer joins mid-status.
    setInterval(draw, 200);
    camera = { track, draw };
    return camera;
  }

  function getMicrophone() {
    audio ??= new AudioContext();
    microphone ??= audio.createMediaStreamDestination();
    void audio.resume().catch(() => {});
    return microphone;
  }

  const MeetingPeer = new Proxy(Peer, {
    construct(target, args) {
      const peer = Reflect.construct(target, args);
      meetingPeers.add(peer);
      return peer;
    },
  });
  window.RTCPeerConnection = MeetingPeer;
  if (window.webkitRTCPeerConnection === Peer) window.webkitRTCPeerConnection = MeetingPeer;
  navigator.mediaDevices.getUserMedia = async options => {
    const captured = await hardwareMedia(options);
    const audioTracks = captured.getAudioTracks();
    if (audioTracks.length) {
      const replacement = getMicrophone().stream.getAudioTracks()[0].clone();
      for (const track of audioTracks) {
        captured.removeTrack(track);
        track.stop();
      }
      captured.addTrack(replacement);
    }
    const videoTracks = captured.getVideoTracks();
    if (videoTracks.length) {
      try {
        const replacement = getCamera().track.clone();
        for (const track of videoTracks) {
          captured.removeTrack(track);
          track.stop();
        }
        captured.addTrack(replacement);
      } catch (error) {
        console.warn('Could not replace the Lark camera track:', error.message);
      }
    }
    return captured;
  };

  function decodedSource(track) {
    const element = document.createElement('audio');
    element.muted = true;
    element.autoplay = true;
    element.hidden = true;
    element.srcObject = new MediaStream([track]);
    (document.body ?? document.documentElement).append(element);
    void element.play().catch(() => {});
    track.addEventListener('ended', () => {
      sources.get(track)?.disconnect();
      sources.delete(track);
      element.remove();
    }, { once: true });
    return audio.createMediaStreamSource(element.srcObject);
  }

  function meetingTracks() {
    return [...meetingPeers].filter(peer => peer.connectionState === 'connected')
      .flatMap(peer => peer.getReceivers())
      .map(receiver => receiver.track)
      .filter(track => track?.kind === 'audio' && track.readyState === 'live');
  }

  window.nemoMeetingAudio = {
    setActivity(next) {
      if (!Object.hasOwn(captions, next) || next === activity) return;
      clearTimeout(resumeListening);
      activity = next;
      camera?.draw();
      if (next === 'completed' || next === 'failed') {
        resumeListening = setTimeout(() => {
          activity = 'listening';
          camera?.draw();
        }, 3000);
      }
    },
    hasAudio: () => meetingTracks().length > 0,
    async offer() {
      getMicrophone();
      await audio.resume();
      lastMeetingAudio = performance.now();
      const input = audio.createMediaStreamDestination();
      const attachTracks = () => {
        for (const track of meetingTracks()) {
          if (sources.has(track)) continue;
          const source = decodedSource(track);
          sources.set(track, source);
          source.connect(input);
        }
      };
      attachTracks();
      const refresh = setInterval(attachTracks, 400);
      realtime = new Peer();
      realtime.addEventListener('connectionstatechange', () => {
        if (realtime.connectionState === 'closed') clearInterval(refresh);
      });
      realtime.addTrack(input.stream.getAudioTracks()[0], input.stream);
      realtime.createDataChannel('oai-events');
      realtime.addEventListener('track', ({track}) => {
        if (track.kind === 'audio') decodedSource(track).connect(microphone);
      });
      await realtime.setLocalDescription(await realtime.createOffer());
      await new Promise(resolve => {
        if (realtime.iceGatheringState === 'complete') {
          resolve();
          return;
        }
        const finish = () => {
          clearTimeout(timer);
          realtime.removeEventListener('icegatheringstatechange', update);
          resolve();
        };
        const update = () => {
          if (realtime.iceGatheringState === 'complete') finish();
        };
        const timer = setTimeout(finish, 1500);
        realtime.addEventListener('icegatheringstatechange', update);
      });
      return realtime.localDescription.sdp;
    },
    async answer(sdp) {
      await realtime.setRemoteDescription({ type: 'answer', sdp });
    },
    connected: () => realtime?.connectionState === 'connected',
    ended: () => {
      if (['failed', 'closed'].includes(realtime?.connectionState)) return true;
      if (meetingTracks().length) lastMeetingAudio = performance.now();
      return performance.now() - lastMeetingAudio > 10000;
    },
  };
}

export async function joinGuestPage(page, url) {
  if (!larkMeeting.test(url)) throw new Error('Invalid Lark meeting URL.');
  const guestUrl = new URL(url);
  const meeting = /^\/(?:j|w)\/([0-9]{9})\/?$/.exec(guestUrl.pathname);
  if (!meeting) throw new Error('Invalid Lark meeting number.');
  // Lark's /j link starts the desktop-app launcher. Its browser entry
  // navigates to /w, which can load the guest form directly.
  guestUrl.pathname = `/w/${meeting[1]}`;
  await page.goto(guestUrl.href, { waitUntil: 'domcontentloaded', timeout: 15000 });
  if (!larkMeeting.test(page.url())) throw new Error('Lark redirected outside the meeting site.');
  const guestName = /姓名|名字|昵称|your name|display name|nickname/i;
  const name = page.getByPlaceholder(guestName)
    .or(page.getByRole('textbox', { name: guestName })).filter({ visible: true }).first();
  await name.fill('Nemo', { timeout: 15000 });
  if (!larkMeeting.test(page.url())) throw new Error('Lark redirected outside the meeting site.');
  const id = page.getByPlaceholder(/^(ID|会议号|Meeting ID)$/i).filter({ visible: true });
  if (await id.count() === 1 && !await id.inputValue()) {
    await id.fill(meeting[1]);
  }
  const button = page.getByRole('button', { name: /^(加入|加入会议|Join|Join meeting)$/i });
  const beta = page.getByText(/^(加入|Join)\s*[（(]Beta[)）]$/i);
  await button.or(beta).filter({ visible: true }).first().click({ timeout: 10000 });
}

async function run(input) {
  const url = process.argv[2];
  if (!larkMeeting.test(url ?? '')) throw new Error('Invalid Lark meeting URL.');
  let chromium;
  try {
    ({ chromium } = createRequire(import.meta.url)('playwright'));
  } catch (error) {
    if (error.code !== 'MODULE_NOT_FOUND') throw error;
    throw new Error('Playwright is required for Lark meeting voice.');
  }
  const browser = await chromium.launch({
    headless: true, channel: 'chromium',
    args: [
      '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
      '--disable-audio-output', '--autoplay-policy=no-user-gesture-required',
    ],
  });
  input.once('close', () => { void browser.close(); });
  try {
    const context = await browser.newContext({ locale: 'zh-CN' });
    await context.addInitScript(installMeetingMedia);
    const page = await context.newPage();
    await joinGuestPage(page, url);
    await page.waitForFunction(() => window.nemoMeetingAudio?.hasAudio(), null, { timeout: 45000 });
    if (!larkMeeting.test(page.url())) throw new Error('Lark redirected outside the meeting site.');
    const unmute = page.getByRole('button', { name: /^(取消静音|打开麦克风|开启麦克风|Unmute|Turn on microphone)/i });
    if (await unmute.count() === 1) await unmute.click({ timeout: 3000 });
    const cameraOn = page.getByRole('button', {
      name: /^(打开摄像头|开启摄像头|Turn on camera|Start video)/i,
    }).filter({ visible: true });
    if (await cameraOn.count() === 1) {
      await cameraOn.click({ timeout: 3000 }).catch(error =>
        console.warn('Could not turn on the Lark status camera:', error.message));
    }
    const offer = await page.evaluate(() => window.nemoMeetingAudio.offer());
    const answer = new Promise(resolve => {
      input.once('line', resolve);
      input.once('close', () => resolve(''));
    });
    send({ sdp: offer });
    const line = await answer;
    if (!line) return;
    const { sdp } = JSON.parse(line);
    await page.evaluate(sdp => window.nemoMeetingAudio.answer(sdp), sdp);
    await page.waitForFunction(() => window.nemoMeetingAudio?.connected(), null, { timeout: 18000 });
    input.on('line', line => {
      try {
        const { activity } = JSON.parse(line);
        if (typeof activity === 'string') {
          void page.evaluate(value => window.nemoMeetingAudio?.setActivity(value), activity)
            .catch(error => {
              if (!page.isClosed()) console.warn('Could not update Lark status:', error.message);
            });
        }
      } catch (error) {
        console.warn('Could not read Lark status:', error.message);
      }
    });
    send({ status: 'connected' });
    await page.waitForFunction(() => window.nemoMeetingAudio?.ended(), null,
      { timeout: 0, polling: 500 });
    send({ status: 'closed' });
  } finally {
    await browser.close();
  }
}

if (process.argv[1] && existsSync(process.argv[1]) &&
    import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  const input = createInterface({ input: process.stdin });
  try {
    await run(input);
  } catch (error) {
    send({ error: error.message });
    process.exitCode = 1;
  } finally {
    input.close();
    process.stdin.unref?.();
  }
}
