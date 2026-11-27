#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include "../tools/types.h"
#include "../tools/error.h"
#include "../tools/flags.h"
#include "../plc/plc.h"
#include "../mme/mme.h"
#include "../ether/channel.h"
static unsigned char buf[1<<20]; static size_t off[256], len[256]; static int n, cur;
signed SendMME (struct plc * p) { return 60; }
signed ReadMME (struct plc * p, uint8_t mmv, uint16_t mmtype)
{ if (cur >= n) return -1; memcpy (p->message, buf + off[cur], len[cur]); p->packetsize = len[cur]; return (signed) len[cur++]; }
signed EthernetHeader (void * m, const uint8_t a [], const uint8_t b [], uint16_t t) { return 14; }
signed QualcommHeader1 (struct qualcomm_fmi * q, uint8_t v, uint16_t t) { return 0; }
char const * MMECode (uint16_t t, uint8_t s) { return "code"; }
signed error (signed status, errno_t number, char const * fmt, ...)
{ va_list ap; va_start (ap, fmt); fprintf (stderr, "plctone: "); vfprintf (stderr, fmt, ap); fprintf (stderr, "\n"); va_end (ap); if (status) exit (status); return -1; }
#include SRC
int main (int argc, char ** argv)
{
	FILE * fp = fopen (argv [1], "rb"); unsigned char h [2]; size_t o = 0;
	while (fread (h, 1, 2, fp) == 2) { len [n] = h [0] | (h [1] << 8); off [n] = o; fread (buf + o, 1, len [n], fp); o += len [n]; n++; }
	static struct channel ch; static struct message msg; static struct plc plc;
	plc.channel = &ch; plc.message = &msg;
	return ToneMaps2 (&plc);
}
