import unittest

import numpy as np

from pont import MixerTrack, SAMPLES


class MixerTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixes_simultaneous_participants_and_clips(self):
        mixer = MixerTrack()
        first = mixer.add("first")
        second = mixer.add("second")
        first.put_nowait(np.full(SAMPLES, 22000, dtype=np.int16))
        second.put_nowait(np.full(SAMPLES, 22000, dtype=np.int16))

        frame = await mixer.recv()
        samples = frame.to_ndarray().reshape(-1)
        self.assertTrue(np.all(samples == 32767))

    async def test_removing_participant_leaves_silence(self):
        mixer = MixerTrack()
        queue = mixer.add("leaving")
        queue.put_nowait(np.full(SAMPLES, 1234, dtype=np.int16))
        mixer.remove("leaving")

        frame = await mixer.recv()
        self.assertTrue(np.all(frame.to_ndarray() == 0))


if __name__ == "__main__":
    unittest.main()
