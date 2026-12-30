// Only this processor feeds the Codex input track when wake detection is enabled.
const detectorRate = 16000;
const packetSamples = 1920;

class MeetingWakeInput extends AudioWorkletProcessor {
  constructor() {
    super();
    this.tracking = false;
    this.generation = 0;
    this.deadline = 0;
    this.closedAt = -1;
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.allocatePacket();
    this.port.onmessage = ({data}) => {
      const sameWindow = data.generation === this.generation;
      const recentAudio = data.capturedAt <= currentFrame && currentFrame - data.capturedAt <= sampleRate;
      if (data.command === 'start') this.tracking = true;
      else if (data.command === 'lock' && sameWindow && this.deadline) this.changeGate(false, 'lock');
      else if (data.command === 'wake' && recentAudio && (sameWindow || (
        !this.deadline && data.generation === this.generation - 1 && data.capturedAt <= this.closedAt
      ))) {
        this.changeGate(true, 'wake', data.generation);
      } else if (data.command === 'extend' && sameWindow && recentAudio && currentFrame < this.deadline) {
        this.deadline = data.capturedAt + 5 * sampleRate;
      }
    };
  }

  allocatePacket() {
    this.packet = new DataView(new ArrayBuffer(packetSamples * 2));
    this.offset = 0;
  }

  changeGate(open, reason, activationGeneration) {
    this.deadline = open ? currentFrame + 5 * sampleRate : 0;
    if (!open) this.closedAt = currentFrame;
    this.generation++;
    this.phase = this.sum = this.count = this.offset = 0;
    this.port.postMessage({ gateOpen: open, generation: this.generation, reason, activationGeneration });
  }

  process(inputs, outputs) {
    if (this.deadline && currentFrame >= this.deadline) this.changeGate(false, 'timeout');
    const input = inputs[0][0];
    if (!input || !this.tracking) return true;
    if (this.deadline) outputs[0][0].set(input.subarray(0, this.deadline - currentFrame));

    for (const sample of input) {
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
        this.port.postMessage({
          pcm: buffer, awake: Boolean(this.deadline), generation: this.generation, capturedAt: currentFrame,
        }, [buffer]);
        this.allocatePacket();
      }
    }
    return true;
  }
}

registerProcessor('nemo-meeting-wake-input', MeetingWakeInput);
