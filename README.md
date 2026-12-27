# Resolink 3D mouse

Fly through [Resonite](https://resonite.com) in desktop mode with a 3Dconnexion SpaceMouse.
It is a small Python script that talks to Resonite over ResoniteLink. No mod is needed.

## Use

You need Python 3.10 or newer.

```
pip install -r requirements.txt
python reso_spacemouse.py
```

1. In Resonite, enable ResoniteLink for the world (dash, Session tab). You need to be its host.
2. Push the SpaceMouse to move. Twist or tilt it to turn, look up or down, and roll.
   Press any of its buttons to stand upright again.

The script finds the ResoniteLink port by itself, which can take 10 seconds, and reconnects when needed.

| Option | Meaning |
| --- | --- |
| `--port 12345` | ResoniteLink port, if you have several worlds open |
| `--user NAME` | Part of your user name, if the world has several users |
| `--speed 15` | Top speed in m/s at normal user scale. By default, your Noclip speed from the Resonite settings |
| `--turn 90` | Top turn rate in degrees per second |

## Notes

- By default, the 3Dconnexion driver turns tilting into mouse wheel scrolling, and buttons can open programs.
  With Resonite in front, open the 3Dconnexion settings and turn these off for it.
- Pushing the SpaceMouse switches your locomotion to **Noclip**, because gravity and collisions would fight it.
  You stay in Noclip until you pick another mode.
- On Windows, the SpaceMouse only moves you while the Resonite window has focus.
- It moves you in the first-person view. The freeform camera is not controlled.
- While you push the SpaceMouse, it overrides the keyboard movement keys.

## License

MIT
