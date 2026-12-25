/* Host test for the snapshot diagnostic core. Synthetic callbacks only. */
#include "diagnostic.c"

static unsigned calls;
static int mark_ok(void) { ++calls; return 1; }
static int mark_fail(void) { ++calls; return 0; }

static int expect(int cond, int code) { return cond ? 0 : code; }

int main(void)
{
	span mem[] = {{8, 16}, {16, 18}};
	span overlap[] = {{8, 16}, {15, 17}};
	conditions syn = {
		SYNTHETIC, 1, 1, 0, 1, mem, 2,
		{10, 12}, {8, 10}, {12, 14}
	};
	conditions caiman = syn;
	conditions unknown = syn;
	conditions no_entry = syn;
	conditions no_return = syn;
	conditions writes_unknown = syn;
	conditions conflict = syn;
	conditions no_output = syn;
	diagnostic d;

	caiman.board = CAIMAN_MP;
	unknown.board = UNKNOWN_BOARD;
	no_entry.entry = 0;
	no_return.returns = 0;
	writes_unknown.writes = -1;
	conflict.memory = overlap;
	no_output.output = 0;

	calls = 0;
	d = ios_pixel_diagnose(&unknown, mark_ok);
	if (expect(d.status == UNKNOWN_TARGET && d.marker_calls == 0 &&
		   d.returned_to_mock == 0 && d.allow_pack == 0 && calls == 0, 1))
		return 1;

	calls = 0;
	d = ios_pixel_diagnose(&caiman, mark_ok);
	if (expect(d.status == BLOCKED && d.marker_calls == 0 &&
		   d.returned_to_mock == 0 && d.allow_pack == 0 && calls == 0, 2))
		return 2;

	calls = 0;
	d = ios_pixel_diagnose(&no_entry, mark_ok);
	if (expect(d.status == NO_ENTRY && d.marker_calls == 0 &&
		   d.allow_pack == 0 && calls == 0, 3))
		return 3;

	calls = 0;
	d = ios_pixel_diagnose(&no_return, mark_ok);
	if (expect(d.status == RETURN_UNKNOWN && d.marker_calls == 0 &&
		   d.allow_pack == 0 && calls == 0, 4))
		return 4;

	calls = 0;
	d = ios_pixel_diagnose(&writes_unknown, mark_ok);
	if (expect(d.status == STORAGE_NOT_CLEARED && d.marker_calls == 0 &&
		   d.allow_pack == 0 && calls == 0, 5))
		return 5;

	calls = 0;
	d = ios_pixel_diagnose(&conflict, mark_ok);
	if (expect(d.status == NO_MAP && d.marker_calls == 0 &&
		   d.allow_pack == 0 && calls == 0, 6))
		return 6;

	calls = 0;
	d = ios_pixel_diagnose(&no_output, mark_ok);
	if (expect(d.status == NO_OUTPUT && d.marker_calls == 0 &&
		   d.allow_pack == 0 && calls == 0, 7))
		return 7;

	calls = 0;
	d = ios_pixel_diagnose(&syn, mark_ok);
	if (expect(d.status == MOCK_MARKER && d.marker_calls == 1 &&
		   d.returned_to_mock == 1 && d.allow_pack == 0 && calls == 1, 8))
		return 8;

	calls = 0;
	d = ios_pixel_diagnose(&syn, mark_fail);
	if (expect(d.status == MARKER_FAILED && d.marker_calls == 1 &&
		   d.returned_to_mock == 1 && d.allow_pack == 0 && calls == 1, 9))
		return 9;

	calls = 0;
	d = ios_pixel_diagnose(0, mark_ok);
	if (expect(d.status == BLOCKED && d.marker_calls == 0 &&
		   d.allow_pack == 0 && calls == 0, 10))
		return 10;

	return 0;
}
