// Echo-cancelled playback for full-duplex voice on loudspeakers.
//
// Browsers only cancel echo for audio they know is "call audio". Audio played straight from the Web Audio API is
// often not used as the echo reference (notably Chrome on Linux), so the agent hears itself. Sending the agent's
// audio through a local WebRTC loopback (this page talks to itself) and playing the received track from an <audio>
// element makes the browser's echo canceller (the same one used for video calls) subtract it from the microphone.
// Result: the guest can talk over Mia and interrupt her on speakers, like in the Gemini app.
//
// Usage: const out = await ArbioAEC.create(audioCtx);  connect sources to out.node;  out.close() when done.
// If anything fails, create() returns null and the page falls back to its half-duplex echo guard.
window.ArbioAEC = {
  async create(ctx) {
    try {
      if (!window.RTCPeerConnection || !ctx.createMediaStreamDestination) return null;
      const dest = ctx.createMediaStreamDestination();
      const a = new RTCPeerConnection(), b = new RTCPeerConnection();
      a.onicecandidate = e => e.candidate && b.addIceCandidate(e.candidate).catch(() => {});
      b.onicecandidate = e => e.candidate && a.addIceCandidate(e.candidate).catch(() => {});
      const el = new Audio();
      el.autoplay = true;
      const gotTrack = new Promise((resolve, reject) => {
        b.ontrack = e => { el.srcObject = e.streams[0] || new MediaStream([e.track]); el.play().then(resolve).catch(reject); };
        setTimeout(() => reject(new Error('loopback timeout')), 4000);
      });
      dest.stream.getAudioTracks().forEach(t => a.addTrack(t, dest.stream));
      const offer = await a.createOffer();
      await a.setLocalDescription(offer);
      await b.setRemoteDescription(offer);
      const answer = await b.createAnswer();
      await b.setLocalDescription(answer);
      await a.setRemoteDescription(answer);
      await gotTrack;
      return {
        node: dest,
        close() { try { a.close(); b.close(); el.pause(); el.srcObject = null; } catch (e) {} },
      };
    } catch (e) {
      console.warn('Echo-cancelled playback unavailable, using half-duplex guard:', e);
      return null;
    }
  },
};
