/** Both wire versions use one bounded UTF-8 JSON object per line. */
export class AppshotValidationError extends Error {}

export const utf8 = new TextEncoder();
const maximumFrameBytes = 65536;

export function encodeFrame(json: string): Uint8Array {
  const bytes = utf8.encode(json + "\n");
  if (bytes.length > maximumFrameBytes) throw new AppshotValidationError("frame_size");
  return bytes;
}

export class AppshotFrames<Message> {
  private bytes: number[] = [];

  constructor(private readonly parse: (bytes: Uint8Array) => Message) {}

  feed(chunk: Uint8Array): Message[] {
    const messages: Message[] = [];
    for (const byte of chunk) {
      if (this.bytes.length + 1 > maximumFrameBytes) {
        this.bytes = [];
        throw new AppshotValidationError("frame_size");
      }
      if (byte === 10) {
        const frame = Uint8Array.from(this.bytes);
        this.bytes = [];
        messages.push(this.parse(frame));
      } else {
        this.bytes.push(byte);
      }
    }
    return messages;
  }

  finish(): void {
    if (this.bytes.length) {
      this.bytes = [];
      throw new AppshotValidationError("incomplete_frame");
    }
  }
}
