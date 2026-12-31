import { fileURLToPath } from 'node:url';

// Code and assets stay pinned to the loaded release. Installed entrypoints stay stable.
export const resourceRoot = new URL('../../', import.meta.url);
const released = /\/dist\/releases\/[a-f0-9]{64}\/$/.test(resourceRoot.pathname);
export const packageRoot = released ? new URL('../../../', resourceRoot) : resourceRoot;
export const sourceRuntime = import.meta.url.endsWith('.ts');
export function packageModule(path: string): URL {
    return new URL(`${sourceRuntime ? 'src' : 'dist'}/${path}.${sourceRuntime ? 'ts' : 'js'}`, packageRoot);
}
export function packagePath(path: string): string { return fileURLToPath(new URL(path, packageRoot)); }
