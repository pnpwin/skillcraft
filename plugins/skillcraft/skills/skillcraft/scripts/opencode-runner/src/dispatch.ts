import { fstatSync } from 'node:fs';
import { Socket } from 'node:net';

export function dispatchChannel(args: string[]): Socket | undefined {
  if (!args.length) return undefined;
  const match = /^--learning-dispatch-fd=([0-9]{1,10})$/.exec(args[0]);
  if (args.length !== 1 || !match || match[0] !== args[0]) {
    throw Error('Expected one --learning-dispatch-fd=N after the request path');
  }
  const fd = Number(match[1]);
  if (fd < 3 || fd > 0x7fff_ffff) throw Error('Invalid Learning dispatch descriptor');
  try {
    if (!fstatSync(fd).isSocket()) throw Error();
    const channel = new Socket({ fd, readable: true, writable: true });
    if (channel.remoteFamily !== undefined) {
      channel.destroy();
      throw Error();
    }
    // Keep a preflight channel error from becoming an unhandled socket event.
    channel.on('error', () => channel.destroy());
    return channel;
  } catch {
    throw Error('Invalid Learning dispatch channel');
  }
}

export class DispatchDenied extends Error {}

export async function waitForDispatch(channel: Socket): Promise<number> {
  const started = performance.now();
  await new Promise<void>((resolve, reject) => {
    const finish = (granted: boolean) => {
      channel.off('data', read);
      channel.off('close', closed);
      if (granted) resolve();
      else reject(new DispatchDenied('Learning dispatch was not granted'));
    };
    const read = (bytes: Buffer) => finish(bytes[0] === 0x2b);
    const closed = () => finish(false);
    if (channel.destroyed) {
      closed();
      return;
    }
    channel.once('data', read);
    channel.once('close', closed);
    channel.write('?\n', 'ascii', (error) => { if (error) closed(); });
  });
  return performance.now() - started;
}
