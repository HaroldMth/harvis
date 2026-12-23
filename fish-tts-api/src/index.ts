import express from "express";
import dotenv from "dotenv";
import { FishAudioClient } from "fish-audio";

dotenv.config();

const app = express();
app.use(express.json());

const fish = new FishAudioClient({ apiKey: process.env.FISH_API_KEY });

app.post("/tts", async (req, res) => {
  const { text, reference_id } = req.body;
  if (!text) return res.status(400).json({ error: "text is required" });

  try {
    const stream = await fish.textToSpeech.convert(
      { text, reference_id },
      "s2-pro"
    );

    res.setHeader("Content-Type", "audio/mpeg");
    for await (const chunk of stream) {
      res.write(Buffer.from(chunk));
    }
    res.end();
  } catch (err: any) {
    console.error(err);
    res.status(500).json({ error: err.message });
  }
});

app.listen(process.env.PORT || 3000, () =>
  console.log(`Fish TTS API running on port ${process.env.PORT || 3000}`)
);
