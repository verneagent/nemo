// The same processor feeds the Codex input track in both meeting modes.
const detectorRate = 16000;
const packetSamples = 1920;
const wakeTailFrames = Math.round(sampleRate * 0.22);

class MeetingWakeInput extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.requireWake = options?.processorOptions?.requireWake ?? true;
    this.recording = false;
    this.captureId = null;
    this.preparedUnmute = 0;
    this.closed = false;
    this.tracking = false;
    this.generation = 0;
    this.deadline = 0;
    this.pendingActivation = undefined;
    this.openAt = 0;
    this.lockAt = 0;
    this.closedAt = -1;
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.allocatePacket();
    this.port.onmessage = ({data}) => {
      if (Number.isInteger(data.recordingId)) {
        if (this.closed) return;
        if (data.prepareUnmute) {
          if (!this.recording) return;
          if (this.captureId !== null && this.offset) this.sendRecording(this.packet.buffer.slice(0, this.offset));
          this.allocatePacket();
          this.preparedUnmute = data.recordingId;
          this.port.postMessage({
            recordingId: data.recordingId, recording: true, prepared: true, generation: this.generation,
          });
          return;
        }
        if (!data.recording && !data.closing
            && (!this.preparedUnmute || this.preparedUnmute !== data.recordingId)) return;
        if (this.captureId !== null) this.sendRecording(this.packet.buffer.slice(0, this.offset), true);
        this.recording = data.recording;
        this.captureId = this.recording && data.captureAudio !== false ? data.recordingId : null;
        this.preparedUnmute = 0;
        this.closed = data.closing === true;
        this.deadline = 0;
        this.closedAt = -1;
        this.nextGeneration();
        this.port.postMessage({
          recordingId: data.recordingId, recording: this.recording, generation: this.generation,
        });
        return;
      }
      if (data.command === 'policy') {
        this.requireWake = data.requireWake;
        this.deadline = 0;
        this.closedAt = -1;
        if (this.recording) this.generation++;
        else this.nextGeneration();
        this.port.postMessage({ policyId: data.policyId, requireWake: this.requireWake, generation: this.generation });
        return;
      }
      if (data.command === 'start') {
        this.tracking = true;
        return;
      }
      if (!this.requireWake || this.recording || this.closed) return;
      const sameWindow = data.generation === this.generation;
      if (this.pendingActivation !== undefined) return;
      const recentAudio = data.capturedAt <= currentFrame && currentFrame - data.capturedAt <= sampleRate;
      if (data.command === 'lock' && sameWindow && this.deadline) this.requestLock();
      else if (data.command === 'wake' && recentAudio && (sameWindow || (
        !this.deadline && data.generation === this.generation - 1 && data.capturedAt <= this.closedAt
      ))) {
        this.prepareWake(data.generation);
      } else if (data.command === 'extend' && sameWindow && recentAudio && currentFrame < this.deadline) {
        this.deadline = data.capturedAt + 5 * sampleRate;
        if (this.lockAt) this.lockAt = Math.max(this.lockAt, data.capturedAt + sampleRate);
      }
    };
  }

  allocatePacket() {
    this.packet = new DataView(new ArrayBuffer(packetSamples * 2));
    this.offset = 0;
  }

  requestLock() {
    // Realtime can end an item on a brief pause while the speaker continues.
    // Let local speech extend the window until there has been time to resume.
    if (!this.lockAt) this.lockAt = currentFrame + sampleRate;
  }

  prepareWake(activationGeneration) {
    this.deadline = 0;
    this.nextGeneration();
    this.pendingActivation = activationGeneration;
    this.openAt = currentFrame + wakeTailFrames;
    this.port.postMessage({ wakeAccepted: true, generation: this.generation });
  }

  openInput() {
    const activationGeneration = this.pendingActivation;
    this.pendingActivation = undefined;
    this.deadline = currentFrame + 5 * sampleRate;
    this.port.postMessage({ gateOpen: true, generation: this.generation, activationGeneration });
  }

  closeInput(reason) {
    this.deadline = 0;
    this.closedAt = currentFrame;
    this.nextGeneration();
    this.port.postMessage({ gateOpen: false, generation: this.generation, reason });
  }

  nextGeneration() {
    this.generation++;
    this.pendingActivation = undefined;
    this.openAt = 0;
    this.lockAt = 0;
    this.phase = this.sum = this.count = this.offset = 0;
  }

  sendRecording(buffer, final = false) {
    this.port.postMessage({ recordingAudio: buffer, captureId: this.captureId, final }, [buffer]);
  }

  process(inputs, outputs) {
    if (this.closed) return true;
    if (this.pendingActivation !== undefined && currentFrame >= this.openAt) this.openInput();
    if (this.lockAt && currentFrame >= this.lockAt) this.closeInput('lock');
    else if (this.deadline && currentFrame >= this.deadline) this.closeInput('timeout');
    const input = inputs[0];
    if (!input[0]) return true;
    if (!this.recording && (!this.requireWake || this.deadline)) {
      const length = this.requireWake
        ? Math.min(this.deadline, this.lockAt || this.deadline) - currentFrame : input[0].length;
      for (const [index, output] of outputs[0].entries()) {
        output.set((input[index] ?? input[0]).subarray(0, length));
      }
    }
    if (!this.recording && (!this.requireWake || !this.tracking || this.pendingActivation !== undefined)) return true;
    if (this.recording && this.captureId === null) return true;

    for (let index = 0; index < input[0].length; index++) {
      const left = input[0][index];
      const sample = (left + (input[1]?.[index] ?? left)) / 2;
      this.phase += detectorRate;
      this.sum += sample;
      this.count++;
      if (this.phase < sampleRate) continue;
      this.phase -= sampleRate;
      const pcm = Math.max(-1, Math.min(1, this.sum / this.count)) * 32767;
      this.packet.setInt16(this.offset, pcm, true);
      this.sum = this.count = 0;
      this.offset += 2;
      if (this.offset === this.packet.byteLength) {
        const buffer = this.packet.buffer;
        if (this.recording) this.sendRecording(buffer);
        else {
          this.port.postMessage({
            pcm: buffer, awake: Boolean(this.deadline), generation: this.generation, capturedAt: currentFrame,
          }, [buffer]);
        }
        this.allocatePacket();
      }
    }
    return true;
  }
}

registerProcessor('nemo-meeting-wake-input', MeetingWakeInput);
