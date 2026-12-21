import { doubaoToolIdentity } from './identity.ts';

// A missing host environment must never route a project command to personal memory.
const native = doubaoToolIdentity(process.env);
if (!native || 'error' in native) {
  console.log(JSON.stringify({ok:false,status:'CONTEXT_MISSING',error:{message:'A local Doubao Work turn is required.'}}));
  process.exitCode = 1;
} else if (process.argv[2] === 'mcp') {
  console.log(JSON.stringify({ok:false,status:'INVALID_INPUT',error:{message:'Doubao Work supports CLI commands only.'}}));
  process.exitCode = 1;
} else {
  await import('../../cli/index.ts');
}
