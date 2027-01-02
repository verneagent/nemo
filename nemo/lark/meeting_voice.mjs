import { existsSync, realpathSync } from 'node:fs';
import { readFile, writeFile } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

// The browser owns media only. The Nemo daemon exchanges SDP and controls the
// existing Codex thread over this child's private stdin/stdout pipes.
const send = value => console.log(JSON.stringify(value));
const larkMeeting = /^https:\/\/vc(?:-[a-z0-9]+)?\.(?:larksuite\.com|feishu\.cn)\//i;

// The guest camera starts before the desktop call has a verified window.
export async function doubaoPortrait() {
  const path = '/Applications/Doubao.app/Contents/Resources/app.icns';
  if (!existsSync(path)) return '';
  try {
    const icon = await readFile(path);
    // ic08 is the 256px PNG representation in the installed macOS app.
    for (let offset = 8; offset + 8 <= icon.length;) {
      const size = icon.readUInt32BE(offset + 4);
      if (size < 8 || offset + size > icon.length) break;
      if (icon.toString('ascii', offset, offset + 4) === 'ic08' &&
          size >= 16 && icon.readUInt32BE(offset + 8) === 0x89504e47) {
        return 'data:image/png;base64,' + icon.toString('base64', offset + 8, offset + size);
      }
      offset += size;
    }
  } catch (error) {
    console.warn('Could not load Doubao portrait:', error.message);
  }
  return '';
}

export function installMeetingMedia({ wakeModule = '', requireWake = false, doubao = false, portrait = '' } = {}) {
  if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) return;
  const Peer = window.RTCPeerConnection;
  const hardwareMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  const meetingPeers = new Set();
  const sources = new Map();
  let audio;
  let microphone;
  let microphoneGain;
  let camera;
  let placeholder;
  if (doubao && portrait) {
    const image = new Image();
    image.onload = () => { placeholder = image; camera?.draw(); };
    image.src = portrait;
  }
  let avatar;
  let avatarAt = 0;
  function attachAvatar({ channel }) {
    if (channel.label !== 'doubao-avatar') return;
    channel.binaryType = 'arraybuffer';
    let decoding = false;
    channel.onmessage = async ({ data }) => {
      if (decoding || !(data instanceof ArrayBuffer) || data.byteLength > 49152) return;
      decoding = true;
      try {
        const frame = await createImageBitmap(new Blob([data], { type: 'image/jpeg' }));
        if (frame.width !== 360 || frame.height !== 360 || channel.readyState !== 'open') {
          frame.close();
          return;
        }
        avatar?.close();
        avatar = frame;
        avatarAt = performance.now();
      } catch (error) {
        console.warn('Invalid Doubao avatar frame:', error.message);
      } finally {
        decoding = false;
      }
    };
    channel.onclose = () => { avatar?.close(); avatar = undefined; };
  }
  let activity = 'connecting';
  let detail = '';
  let resumeListening;
  let realtime;
  let lastMeetingAudio;
  let codexSpeechMeter;
  let wakeInput;
  let wakeOutput;
  let wakeRequired = requireWake;
  let wakeGeneration;
  let awaitingWakeReply = false;
  let latestResponseId;
  let latestAudioResponseId;
  let audibleResponseId;
  let finishReplyTimer;
  let latestUserStart;
  const mutedResponses = new Set();
  let recording = false;
  let recordingChange;
  let recordingFrames = Promise.resolve();
  let nativeSpeechBoundaries = false;
  const voiceItems = new Map();
  const speechSamples = new Float32Array(512);
  const captions = {
    connecting: '正在连接',
    listening: '',
    thinking: '',
    reasoning: '思考中',
    reading: '正在读取文件',
    searching: '正在查资料',
    editing: '正在修改文件',
    testing: '正在跑测试',
    running: '正在执行命令',
    'using-tool': '正在使用工具',
    completed: '已完成',
    failed: '任务未完成',
  };

  function progressLines(context, text, width) {
    const lines = [];
    let line = '';
    for (const character of text) {
      const next = line + character;
      if (context.measureText(next).width <= width) {
        line = next;
        continue;
      }
      if (lines.length === 1) {
        const chars = Array.from(line);
        while (chars.length && context.measureText(chars.join('') + '…').width > width) chars.pop();
        return [lines[0], chars.join('').trimEnd() + '…'];
      }
      lines.push(line.trimEnd());
      line = character.trimStart();
    }
    if (line) lines.push(line);
    return lines;
  }

  // Based on open-xiaoai-deploy's 方眼: a rounded eye and a separate pupil.
  function drawEyes(context, now, blink, accent, pose, voiceLevel) {
    if (pose === 'sleeping') {
      // Match the 方眼 off pose with two low, dim lids and no pupils.
      context.fillStyle = '#8294a8';
      context.globalAlpha = 0.35;
      for (const center of [243, 397]) {
        context.beginPath();
        context.roundRect(center - 44, 136, 88, 16, 8);
        context.fill();
      }
      context.globalAlpha = 1;
      return;
    }
    const active = !['connecting', 'listening', 'completed', 'failed'].includes(pose);
    const scanning = pose === 'searching';
    const reasoning = pose === 'reasoning';
    const speaking = pose === 'speaking';
    const phase = now / (scanning ? 310 : 680);
    const gazeX = (scanning ? 23 : 5) * Math.sin(phase);
    const gazeY = (reasoning ? -20 : 0) + 3 * Math.sin(now / 840);
    const width = scanning ? 124 : 112;
    const height = (active ? 111 : 132) * (1 + 0.025 * Math.sin(now / 570))
      + (speaking ? 8 + Math.min(voiceLevel * 120, 19) : 0);
    const visibleHeight = height * (1 - 0.9 * blink);
    const top = 144 - visibleHeight / 2;
    const radius = Math.min(42, visibleHeight / 2);
    const fill = context.createLinearGradient(0, top, 0, top + visibleHeight);
    fill.addColorStop(0, '#eefaff');
    fill.addColorStop(1, accent);
    for (const center of [243, 397]) {
      const left = center + gazeX * 0.23 - width / 2;
      context.fillStyle = accent + '28';
      context.beginPath();
      context.roundRect(left - 7, top - 7, width + 14, visibleHeight + 14, radius + 7);
      context.fill();
      context.fillStyle = fill;
      context.beginPath();
      context.roundRect(left, top, width, visibleHeight, radius);
      context.fill();
      if (visibleHeight < 47) continue;
      const px = center + gazeX;
      const py = 144 + gazeY;
      const pupil = Math.min(29, visibleHeight * 0.32);
      context.fillStyle = '#0a1118';
      context.beginPath();
      context.arc(px, py, pupil, 0, Math.PI * 2);
      context.fill();
      context.fillStyle = '#eefaff';
      context.beginPath();
      context.arc(px - pupil * 0.34, py - pupil * 0.38, pupil * 0.24, 0, Math.PI * 2);
      context.fill();
    }
  }

  function getCamera() {
    if (camera) return camera;
    const canvas = document.createElement('canvas');
    canvas.width = 640;
    canvas.height = 360;
    const context = canvas.getContext('2d');
    const fps = 24;
    const progressFont = '19.2px system-ui, "PingFang SC", "Noto Sans CJK SC", sans-serif';
    const captionCenter = canvas.width / 2;
    const captionWidth = canvas.width - 80;
    const [track] = canvas.captureStream(fps).getVideoTracks();
    let blinkAt = performance.now() + 2400;
    let lastDetail = '';
    let lines = [];
    let speakingUntil = 0;
    const draw = () => {
      const now = performance.now();
      if (now >= blinkAt + 220) blinkAt = now + 2500 + 2000 * Math.random();
      const blink = now < blinkAt ? 0 : Math.sin(Math.PI * (now - blinkAt) / 220) ** 2;
      const accent = activity === 'failed' ? '#fda4af' :
        activity === 'listening' || activity === 'completed' ? '#5eead4' : '#93c5fd';
      const outputMuted = wakeOutput?.gain.value === 0;
      const voiceLevel = outputMuted ? 0 : audioLevel(codexSpeechMeter);
      if (outputMuted) speakingUntil = 0;
      if (voiceLevel >= 0.008) speakingUntil = now + 200;
      const exchangingSpeech = voiceItems.size > 0 || awaitingWakeReply || audibleResponseId !== undefined;
      const waitingForWake = wakeRequired && wakeGeneration === undefined && !exchangingSpeech &&
        (activity === 'listening' || activity === 'connecting');
      const pose = now < speakingUntil ? 'speaking' : waitingForWake ? 'sleeping' : activity;
      context.fillStyle = '#101a2b';
      context.fillRect(0, 0, canvas.width, canvas.height);
      const showDetail = detail && activity !== 'listening';
      if (showDetail && detail !== lastDetail) {
        lastDetail = detail;
        context.font = `500 ${progressFont}`;
        lines = progressLines(context, detail, captionWidth);
      }
      const picture = avatar && now - avatarAt < 1200 ? avatar : placeholder ?? avatar;
      if (!doubao) {
        drawEyes(context, now, blink, accent, pose, voiceLevel);
      } else if (picture) {
        context.save();
        context.beginPath();
        // Leave room above the first baseline when progress wraps.
        const radius = showDetail && lines.length > 1 ? 88 : 106;
        const centerY = 75 + radius;
        context.arc(captionCenter, centerY, radius, 0, 2 * Math.PI);
        context.clip();
        if (picture === placeholder) {
          // Crop the transparent border and rounded white app tile.
          context.drawImage(picture, 44, 44, 168, 168, captionCenter - radius, 75, radius * 2, radius * 2);
        } else {
          context.drawImage(picture, captionCenter - radius, 75, radius * 2, radius * 2);
        }
        context.restore();
      } else {
        context.fillStyle = '#f8fafc';
        context.textAlign = 'center';
        context.font = '600 52px system-ui, sans-serif';
        context.fillText('豆包', 320, 197);
      }
      context.fillStyle = accent;
      context.font = '600 24px system-ui, sans-serif';
      context.textAlign = 'start';
      context.fillText('Nemo', 40, 52);
      context.textAlign = 'center';
      let caption = pose === 'speaking' && activity === 'reasoning' ? '' : captions[activity];
      if (activity === 'listening' && wakeRequired && pose !== 'speaking') {
        const waiting = doubao ? '说“豆包 豆包”或“你好 豆包”' : '等待唤醒';
        caption = wakeGeneration === undefined ? waiting : '正在听';
      }
      if (caption) {
        context.fillStyle = '#f8fafc';
        context.font = `700 ${progressFont}`;
        context.fillText(caption, captionCenter, 56, captionWidth);
      }
      if (showDetail) {
        context.fillStyle = '#c6d2e1';
        context.font = `500 ${progressFont}`;
        const lineHeight = 33;
        const lastBaseline = canvas.height - 45;
        const firstBaseline = lastBaseline - (lines.length - 1) * lineHeight;
        lines.forEach((line, index) => context.fillText(line, captionCenter, firstBaseline + index * lineHeight));
      }
    };
    draw();
    setInterval(draw, 1000 / fps);
    camera = { track, draw };
    return camera;
  }

  function getMicrophone() {
    audio ??= new AudioContext();
    if (!microphone) {
      microphone = audio.createMediaStreamDestination();
      microphoneGain = audio.createGain();
      microphoneGain.connect(microphone);
    }
    void audio.resume().catch(() => {});
    return microphone;
  }

  function audioLevel(meter) {
    if (!meter) return 0;
    meter.getFloatTimeDomainData(speechSamples);
    let energy = 0;
    for (const sample of speechSamples) energy += sample * sample;
    return Math.sqrt(energy / speechSamples.length);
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
    const source = audio.createMediaStreamSource(element.srcObject);
    track.addEventListener('ended', () => {
      source.disconnect();
      sources.delete(track);
      element.remove();
    }, { once: true });
    return source;
  }

  function meetingTracks(kind = 'audio') {
    return [...meetingPeers].filter(peer => peer.connectionState === 'connected')
      .flatMap(peer => peer.getReceivers())
      .map(receiver => receiver.track)
      .filter(track => track?.kind === kind && track.readyState === 'live');
  }

  function captureMeetingFrame() {
    const incoming = new Set(meetingTracks('video').filter(track => track.enabled && !track.muted));
    let selected;
    let selectedArea = 0;
    let selectedShare = false;
    for (const video of document.querySelectorAll('video')) {
      if (video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA || !video.videoWidth || !video.videoHeight
          || !video.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;
      const track = video.srcObject?.getVideoTracks?.().find(candidate => incoming.has(candidate));
      if (!track) continue;
      const { left, right, top, bottom } = video.getBoundingClientRect();
      const width = Math.min(right, innerWidth) - Math.max(left, 0);
      const height = Math.min(bottom, innerHeight) - Math.max(top, 0);
      if (width <= 0 || height <= 0) continue;
      const area = width * height;
      const share = Boolean(track.getSettings().displaySurface);
      if (!selected || (share && !selectedShare) || (share === selectedShare && area > selectedArea)) {
        selected = video;
        selectedArea = area;
        selectedShare = share;
      }
    }
    if (!selected) throw new Error('There is no visible incoming Lark meeting video right now.');
    const canvas = document.createElement('canvas');
    const scale = Math.min(1, 1600 / Math.max(selected.videoWidth, selected.videoHeight));
    canvas.width = Math.max(1, Math.round(selected.videoWidth * scale));
    canvas.height = Math.max(1, Math.round(selected.videoHeight * scale));
    canvas.getContext('2d').drawImage(selected, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL('image/jpeg', 0.86);
  }

  async function meetingAudioOutput() {
    const senders = [...meetingPeers].filter(peer => peer.connectionState === 'connected')
      .flatMap(peer => peer.getTransceivers())
      .filter(transceiver => ['sendonly', 'sendrecv'].includes(transceiver.currentDirection))
      .map(transceiver => transceiver.sender)
      .filter(sender => sender.track?.kind === 'audio');
    const active = senders.filter(({track}) => track.enabled && track.readyState === 'live');
    const stats = await Promise.all(senders.map(sender => sender.getStats()));
    let packets = 0;
    let energy = null;
    for (const report of stats) {
      for (const entry of report.values()) {
        if (entry.type === 'outbound-rtp' && entry.kind === 'audio') packets += entry.packetsSent ?? 0;
        if (entry.type === 'media-source' && entry.kind === 'audio' && typeof entry.totalAudioEnergy === 'number') {
          energy = (energy ?? 0) + entry.totalAudioEnergy;
        }
      }
    }
    return { senders: senders.length, enabled: active.length, packets, energy };
  }

  function requestWakeLock(generation) {
    if (wakeGeneration !== undefined && generation === wakeGeneration && audibleResponseId === undefined) {
      awaitingWakeReply = true;
    }
    wakeInput?.port.postMessage({ command: 'lock', generation });
  }

  function discardResponse(id) {
    if (typeof id !== 'string') return;
    mutedResponses.add(id);
    if (mutedResponses.size > 16) mutedResponses.delete(mutedResponses.values().next().value);
  }

  function startRemoteSpeech(id) {
    if (typeof id !== 'string' || wakeGeneration === undefined) return false;
    nativeSpeechBoundaries = true;
    if (voiceItems.size >= 8) voiceItems.delete(voiceItems.keys().next().value);
    voiceItems.set(id, wakeGeneration);
    awaitingWakeReply = false;
    wakeOutput.gain.value = 0;
    return true;
  }

  function endRemoteSpeech(id) {
    if (!voiceItems.has(id)) return;
    const generation = voiceItems.get(id);
    voiceItems.delete(id);
    if (audibleResponseId === undefined) awaitingWakeReply = true;
    requestWakeLock(generation);
  }

  function startReply(id, matchesNewInput) {
    if (typeof id !== 'string') return;
    latestAudioResponseId = id;
    if (!wakeRequired || recording || recordingChange) return;
    if (mutedResponses.has(id)) {
      wakeOutput.gain.value = 0;
    } else if (matchesNewInput || wakeOutput.gain.value !== 0) {
      clearTimeout(finishReplyTimer);
      awaitingWakeReply = false;
      audibleResponseId = id;
      wakeOutput.gain.value = 1;
    } else {
      discardResponse(id);
    }
    camera?.draw();
  }

  function endReply(id, drainDelay = 0) {
    if (typeof id !== 'string' || id !== audibleResponseId) return;
    clearTimeout(finishReplyTimer);
    const drained = () => {
      if (id !== audibleResponseId) return;
      audibleResponseId = undefined;
      camera?.draw();
    };
    if (drainDelay) finishReplyTimer = setTimeout(drained, drainDelay);
    else drained();
  }

  window.nemoMeetingAudio = {
    captureMeetingFrame,
    async setRecording(recordingId, enabled, closing = false, prepareUnmute = false, captureAudio = true) {
      if (!wakeInput) throw new Error('The meeting audio gate is unavailable.');
      if (closing && !recording && !recordingChange) return;
      if (enabled || closing) {
        microphoneGain.gain.value = 0;
      }
      recordingChange?.reject(new Error('Recording mode was superseded.'));
      return new Promise((resolve, reject) => {
        recordingChange = { id: recordingId, resolve, reject, closing, prepareUnmute };
        wakeInput.port.postMessage({ recordingId, recording: enabled, closing, prepareUnmute, captureAudio });
      });
    },
    setWakePolicy(policyId, requireWake) {
      if (!wakeInput) throw new Error('The meeting audio gate is unavailable.');
      wakeInput.port.postMessage({ command: 'policy', policyId, requireWake });
    },
    setWakeGate(command, generation, capturedAt) {
      if (command !== 'lock') {
        wakeInput?.port.postMessage({ command, generation, capturedAt });
      } else if (!nativeSpeechBoundaries) {
        requestWakeLock(generation);
      }
    },
    setActivity(next, text = '') {
      if (!Object.hasOwn(captions, next)) return;
      detail = typeof text === 'string' ? text : '';
      if (next === activity) {
        camera?.draw();
        return;
      }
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
    meetingAudioOutput,
    async offer() {
      getMicrophone();
      await audio.resume();
      lastMeetingAudio = performance.now();
      const input = audio.createMediaStreamDestination();
      if (wakeModule) {
        const moduleUrl = URL.createObjectURL(new Blob([wakeModule], { type: 'text/javascript' }));
        try {
          await audio.audioWorklet.addModule(moduleUrl);
        } finally {
          URL.revokeObjectURL(moduleUrl);
        }
        wakeOutput = audio.createGain();
        wakeOutput.connect(microphoneGain);
        wakeInput = new AudioWorkletNode(audio, 'nemo-meeting-wake-input', {
          channelCount: 2, channelCountMode: 'explicit', outputChannelCount: [2],
          processorOptions: { requireWake },
        });
        wakeInput.port.onmessage = ({data}) => {
          if (data.recordingAudio) {
            const encoded = btoa(String.fromCharCode(...new Uint8Array(data.recordingAudio)));
            recordingFrames = recordingFrames
              .then(() => window.nemoRecordingFrame(encoded, data.captureId, data.final))
              .catch(error => console.warn('Could not pass Lark audio to the local recorder:', error.message));
            return;
          }
          if (Number.isInteger(data.recordingId)) {
            if (recordingChange?.id !== data.recordingId
                || recordingChange.prepareUnmute !== (data.prepared === true)) return;
            const { resolve, closing } = recordingChange;
            recordingChange = undefined;
            if (data.prepared) {
              // Keep capturing with both voice paths closed until the daemon
              // receives this barrier and explicitly commits the switch.
              void recordingFrames.then(() => resolve(data));
              return;
            }
            recording = data.recording;
            wakeGeneration = undefined;
            awaitingWakeReply = false;
            audibleResponseId = undefined;
            latestUserStart = undefined;
            nativeSpeechBoundaries = false;
            voiceItems.clear();
            mutedResponses.clear();
            wakeOutput.gain.value = 1;
            if (!recording && !closing) microphoneGain.gain.value = 1;
            camera?.draw();
            if (closing) void recordingFrames.then(() => resolve(data));
            else resolve(data);
            return;
          }
          if (Number.isInteger(data.policyId)) {
            wakeRequired = data.requireWake;
            wakeGeneration = undefined;
            awaitingWakeReply = false;
            audibleResponseId = undefined;
            latestUserStart = undefined;
            nativeSpeechBoundaries = false;
            voiceItems.clear();
            mutedResponses.clear();
            wakeOutput.gain.value = 1;
            camera?.draw();
            // The worklet owns the input gate. Changing it leaves Codex's
            // current reply playing and sends no realtime control events.
            void window.nemoWakePolicyApplied(data.policyId, data.generation, data.requireWake).catch(error =>
              console.warn('Could not acknowledge the Lark wake policy:', error.message));
            return;
          }
          if (data.wakeAccepted) {
            if (recording || recordingChange) return;
            wakeGeneration = undefined;
            awaitingWakeReply = false;
            audibleResponseId = undefined;
            latestUserStart = undefined;
            voiceItems.clear();
            discardResponse(latestResponseId);
            discardResponse(latestAudioResponseId);
            wakeOutput.gain.value = 0;
            camera?.draw();
            return;
          }
          if (typeof data.gateOpen === 'boolean') {
            if (recording || recordingChange) return;
            wakeGeneration = data.gateOpen ? data.generation : undefined;
            if (data.gateOpen) {
              wakeOutput.gain.value = 0;
              void window.nemoWakeOpened(data.activationGeneration).catch(error =>
                console.warn('Lark wake detector acknowledgement failed:', error.message));
            }
            camera?.draw();
            return;
          }
          const { pcm, awake, generation, capturedAt } = data;
          const encoded = btoa(String.fromCharCode(...new Uint8Array(pcm)));
          void window.nemoWakeFrame(encoded, awake, generation, capturedAt).catch(error =>
            console.warn('Lark wake detector frame failed:', error.message));
        };
        wakeInput.connect(input);
      }
      const attachTracks = () => {
        for (const track of meetingTracks()) {
          if (sources.has(track)) continue;
          const source = decodedSource(track);
          sources.set(track, source);
          source.connect(wakeInput ?? input);
        }
      };
      attachTracks();
      const refresh = setInterval(attachTracks, 400);
      realtime = new Peer();
      if (doubao) realtime.addEventListener('datachannel', attachAvatar);
      realtime.addEventListener('connectionstatechange', () => {
        if (realtime.connectionState === 'closed') clearInterval(refresh);
      });
      realtime.addTrack(input.stream.getAudioTracks()[0], input.stream);
      const realtimeEvents = realtime.createDataChannel('oai-events');
      if (wakeInput) realtimeEvents.addEventListener('message', ({data}) => {
        let event;
        try {
          event = JSON.parse(data);
        } catch (error) {
          console.warn('Could not read Codex realtime event:', error.message);
          return;
        }
        const type = event?.type;
        if (type === 'turn.created' || type === 'turn.done') {
          // Codex v3 exposes transcript turns on the event channel.
          const {id, role, start_ms: startedAt} = event.turn ?? {};
          if (type === 'turn.created') {
            if (role === 'user' && startRemoteSpeech(id)) latestUserStart = startedAt;
            if (role === 'assistant') {
              // The assistant can start before the final user transcript.
              const newerThanUser = latestUserStart === undefined || startedAt >= latestUserStart;
              if (!newerThanUser) discardResponse(id);
              startReply(id, newerThanUser && (awaitingWakeReply || voiceItems.size > 0));
            }
          } else if (role === 'user') {
            endRemoteSpeech(id);
          } else if (role === 'assistant') {
            // The final transcript can arrive before the media track drains.
            endReply(id, 1200);
          }
        } else if (type === 'input_audio_buffer.speech_started') {
          startRemoteSpeech(event.item_id);
        } else if (type === 'input_audio_buffer.speech_stopped') {
          endRemoteSpeech(event.item_id);
        } else if (type === 'response.created') {
          latestResponseId = event.response?.id;
          if (wakeOutput.gain.value === 0 && !awaitingWakeReply
              && (nativeSpeechBoundaries || wakeGeneration === undefined)) {
            discardResponse(latestResponseId);
          }
        } else if (type === 'output_audio_buffer.started') {
          startReply(event.response_id, awaitingWakeReply);
        } else if (type === 'output_audio_buffer.stopped' || type === 'output_audio_buffer.cleared') {
          endReply(event.response_id);
        }
      });
      realtime.addEventListener('track', ({track}) => {
        if (track.kind !== 'audio') return;
        const source = decodedSource(track);
        const meter = audio.createAnalyser();
        meter.fftSize = speechSamples.length;
        source.connect(meter);
        source.connect(wakeOutput ?? microphoneGain);
        codexSpeechMeter = meter;
        track.addEventListener('ended', () => {
          if (codexSpeechMeter === meter) codexSpeechMeter = undefined;
        }, { once: true });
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

export async function enableGuestMicrophone(page) {
  const unmute = page.getByRole('button', {
    name: /^(?:取消静音|解除静音|打开麦克风|开启麦克风|Unmute(?: microphone| mic| myself)?|Turn on (?:the )?(?:microphone|mic))\s*(?:[(（][^)）]*[)）])?$/i,
  }).filter({ visible: true }).first();
  const mute = page.getByRole('button', {
    name: /^(?:静音|关闭麦克风|Mute(?: microphone| mic| myself)?|Turn off (?:the )?(?:microphone|mic))\s*(?:[(（][^)）]*[)）])?$/i,
  }).filter({ visible: true }).first();
  try {
    await unmute.or(mute).first().waitFor({ state: 'visible', timeout: 3000 });
  } catch (error) {
    if (error.name !== 'TimeoutError') throw error;
    console.warn('Could not identify the Lark guest microphone control:', error.message);
    return;
  }
  if (!await unmute.isVisible()) return;
  await unmute.click({ timeout: 3000 });
  await unmute.waitFor({ state: 'hidden', timeout: 3000 }).catch(error => {
    throw new Error('The Lark guest microphone stayed muted after clicking Unmute.', { cause: error });
  });
}

async function leaveGuestPage(page) {
  const name = /^(?:离开(?:会议|通话)?|退出(?:会议|通话)?|挂断(?:会议|通话)?|Leave(?: (?:the )?(?:meeting|call))?|Hang up)$/i;
  const button = page.getByRole('button', { name }).filter({ visible: true }).first();
  await button.click({ timeout: 1000 });
  const popup = page.getByRole('dialog').or(page.getByRole('alertdialog')).or(page.getByRole('menu'));
  const confirm = popup.getByRole('button', { name }).or(popup.getByRole('menuitem', { name }))
    .filter({ visible: true }).first();
  const needsConfirmation = await Promise.race([
    confirm.waitFor({ state: 'visible', timeout: 800 }).then(() => true),
    button.waitFor({ state: 'hidden', timeout: 800 }).then(() => false),
  ]);
  if (needsConfirmation || await confirm.isVisible()) {
    await confirm.click({ timeout: 600 });
    await button.waitFor({ state: 'hidden', timeout: 600 });
  }
}

async function run(input) {
  const url = process.argv[2];
  if (!larkMeeting.test(url ?? '')) throw new Error('Invalid Lark meeting URL.');
  const requireWake = process.argv.includes('--wake-word');
  const doubao = process.argv.includes('--doubao-camera');
  let chromium;
  try {
    ({ chromium } = createRequire(import.meta.url)('playwright'));
  } catch (error) {
    if (error.code !== 'MODULE_NOT_FOUND') throw error;
    throw new Error('Playwright is required for Lark meeting voice.');
  }
  let browser;
  let page;
  let joined = false;
  let connected = false;
  let stopRequested = false;
  let closing;
  let wakeRequired = requireWake;
  let wakeStatsTimer;
  let wakePackets = 0;
  let wakePeakRms = 0;
  let wakeDetections = 0;
  let wakeOpenings = 0;
  const logAudioOutput = async label => {
    try {
      const output = await page.evaluate(() => window.nemoMeetingAudio.meetingAudioOutput());
      if (!output || !Number.isInteger(output.senders)) return;
      console.error(`Lark audio output (${label}): senders=${output.senders} enabled=${output.enabled} ` +
        `packets=${output.packets} energy=${output.energy ?? 'unknown'}`);
    } catch (error) {
      if (!page.isClosed()) console.warn('Could not read the Lark audio output:', error.message);
    }
  };
  const logWakeStats = () => {
    if (!connected || !wakeRequired) return;
    const level = wakePeakRms ? Math.round(20 * Math.log10(wakePeakRms / 32768)) : 'silent';
    console.error(`Lark wake audio: packets=${wakePackets} max_rms_dbfs=${level} ` +
      `detections=${wakeDetections} opened=${wakeOpenings}`);
    wakePackets = wakePeakRms = wakeDetections = wakeOpenings = 0;
  };
  const closeBrowser = () => closing ??= (async () => {
    if (joined && !page.isClosed()) {
      if (connected) {
        void logAudioOutput('leaving');
        let timer;
        try {
          const receipt = await Promise.race([
            page.evaluate(() => window.nemoMeetingAudio.setRecording(0, false, true)),
            new Promise(resolve => { timer = setTimeout(resolve, 500); }),
          ]);
          if (receipt?.recordingId === 0) send(receipt);
        } catch (error) {
          console.warn('Could not flush the Lark recording:', error.message);
        } finally {
          clearTimeout(timer);
        }
      }
      await leaveGuestPage(page).catch(error => console.warn('Could not confirm leaving Lark meeting:', error.message));
    }
    await browser.close();
  })();
  const stop = () => {
    stopRequested = true;
    if (browser) void closeBrowser().catch(error => console.warn('Could not close Lark browser:', error.message));
  };
  const captureSnapshot = async (snapshotId, snapshotPath) => {
    try {
      if (!connected || closing || stopRequested || !larkMeeting.test(page.url())) {
        throw new Error('The Lark meeting is no longer connected.');
      }
      const frame = await page.evaluate(() => window.nemoMeetingAudio.captureMeetingFrame());
      const prefix = 'data:image/jpeg;base64,';
      if (typeof frame !== 'string' || !frame.startsWith(prefix) || frame.length > 2_000_000) {
        throw new Error('The meeting browser did not return a valid JPEG frame.');
      }
      if (closing || stopRequested) throw new Error('The Lark meeting is no longer connected.');
      await writeFile(snapshotPath, Buffer.from(frame.slice(prefix.length), 'base64'), { flag: 'wx', mode: 0o600 });
      send({ snapshotId, captured: true });
    } catch (error) {
      send({ snapshotId, snapshotError: error.message });
    }
  };
  input.once('close', stop);
  browser = await chromium.launch({
    headless: true, channel: 'chromium',
    args: [
      '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
      '--disable-audio-output', '--autoplay-policy=no-user-gesture-required',
    ],
  });
  try {
    if (stopRequested) return;
    const context = await browser.newContext({ locale: 'zh-CN' });
    const worklet = await readFile(new URL('./meeting_wake.mjs', import.meta.url), 'utf8');
    await context.exposeBinding('nemoWakeFrame', ({frame}, pcm, awake, generation, capturedAt) => {
      if (frame.parentFrame() || !larkMeeting.test(frame.url())) return;
      const samples = Buffer.from(pcm, 'base64');
      let energy = 0;
      for (let i = 0; i + 1 < samples.length; i += 2) energy += samples.readInt16LE(i) ** 2;
      if (samples.length >= 2) wakePeakRms = Math.max(wakePeakRms, Math.sqrt(2 * energy / samples.length));
      wakePackets++;
      send({ wakeAudio: pcm, awake, generation, capturedAt });
    });
    await context.exposeBinding('nemoWakeOpened', ({frame}, generation) => {
      if (!frame.parentFrame() && larkMeeting.test(frame.url())) {
        wakeOpenings++;
        send({ wakeOpened: generation });
        void logAudioOutput('wake');
      }
    });
    await context.exposeBinding('nemoWakePolicyApplied', ({frame}, policyId, generation, required) => {
      if (frame.parentFrame() || !larkMeeting.test(frame.url())) return;
      if (typeof required === 'boolean' && required !== wakeRequired) {
        logWakeStats();
        wakeRequired = required;
      }
      send({ policyId, generation });
    });
    await context.exposeBinding('nemoRecordingFrame', ({frame}, recordingAudio, captureId, final) => {
      if (!frame.parentFrame() && larkMeeting.test(frame.url())) send({ recordingAudio, captureId, final });
    });
    const portrait = doubao ? await doubaoPortrait() : '';
    await context.addInitScript(installMeetingMedia, { wakeModule: worklet, requireWake, doubao, portrait });
    page = await context.newPage();
    await joinGuestPage(page, url);
    joined = true;
    await page.waitForFunction(() => window.nemoMeetingAudio?.hasAudio(), null, { timeout: 45000 });
    if (!larkMeeting.test(page.url())) throw new Error('Lark redirected outside the meeting site.');
    await enableGuestMicrophone(page);
    const cameraOn = page.getByRole('button', {
      name: /^(打开摄像头|开启摄像头|Turn on camera|Start video)/i,
    }).filter({ visible: true });
    if (await cameraOn.count() === 1) {
      await cameraOn.click({ timeout: 3000 }).catch(error =>
        console.warn('Could not turn on the Lark status camera:', error.message));
    }
    const offer = await page.evaluate(() => window.nemoMeetingAudio.offer());
    let acceptAnswer;
    const answer = new Promise(resolve => {
      acceptAnswer = resolve;
      input.once('close', () => resolve(''));
    });
    input.on('line', line => {
      try {
        const {
          sdp, activity, detail, gate, generation, capturedAt, policyId, requireWake,
          recordingId, recording, prepareUnmute, captureAudio, snapshotId, snapshotPath,
        } = JSON.parse(line);
        if (typeof sdp === 'string') acceptAnswer(sdp);
        if (Number.isInteger(snapshotId) && typeof snapshotPath === 'string') {
          void captureSnapshot(snapshotId, snapshotPath);
        }
        if (Number.isInteger(policyId) && typeof requireWake === 'boolean') {
          void page.evaluate(({policyId, requireWake}) => window.nemoMeetingAudio.setWakePolicy(policyId, requireWake),
            { policyId, requireWake }).catch(error => send({ policyId, policyError: error.message }));
        }
        if (Number.isInteger(recordingId) && typeof recording === 'boolean') {
          void page.evaluate(
            ({recordingId, recording, prepareUnmute, captureAudio}) =>
              window.nemoMeetingAudio.setRecording(recordingId, recording, false, prepareUnmute, captureAudio),
            { recordingId, recording, prepareUnmute: prepareUnmute === true, captureAudio: captureAudio !== false },
          ).then(send, error => send({ recordingId, prepared: prepareUnmute === true, recordingError: error.message }));
        }
        if (gate === 'wake' || gate === 'extend' || gate === 'lock') {
          if (gate === 'wake') wakeDetections++;
          void page.evaluate(({gate, generation, capturedAt}) => window.nemoMeetingAudio?.setWakeGate(gate, generation, capturedAt),
            { gate, generation, capturedAt }).catch(error => {
              if (!page.isClosed()) console.warn('Could not set the Lark wake gate:', error.message);
            });
        }
        if (typeof activity === 'string') {
          void page.evaluate(
            progress => window.nemoMeetingAudio?.setActivity(progress.activity, progress.detail),
            { activity, detail })
            .catch(error => {
              if (!page.isClosed()) console.warn('Could not update Lark status:', error.message);
            });
        }
      } catch (error) {
        console.warn('Could not read Lark status:', error.message);
      }
    });
    send({ sdp: offer });
    const sdp = await answer;
    if (!sdp) return;
    await page.evaluate(sdp => window.nemoMeetingAudio.answer(sdp), sdp);
    await page.waitForFunction(() => window.nemoMeetingAudio?.connected(), null, { timeout: 18000 });
    connected = true;
    send({ status: 'connected' });
    void logAudioOutput('connected');
    await page.evaluate(() => window.nemoMeetingAudio.setWakeGate('start'));
    wakeStatsTimer = setInterval(logWakeStats, 10000);
    await page.waitForFunction(() => window.nemoMeetingAudio?.ended(), null,
      { timeout: 0, polling: 500 });
  } catch (error) {
    if (!stopRequested) throw error;
  } finally {
    clearInterval(wakeStatsTimer);
    logWakeStats();
    input.removeListener('close', stop);
    await closeBrowser();
  }
  if (connected) send({ status: 'closed' });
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
