# Checking a Geometry Against the Motion Its Sensors Measured

Below its first elastic mode a structure moves as a rigid body, and a rigid body has six motions:
three translations and three rotations. Every channel of a test then reads some mix of those six,
and the mix depends only on where its sensor is and which way it points. Rigid Body Check uses
that to check a geometry against a time history. It filters the channels to a band below the
first elastic mode, fits the six rigid-body shapes of the geometry to them, carries the fit back
out to the channels, and scores each channel against what came back.

A geometry that has every sensor where it is and turned as it is gives each channel back as it
was measured. A sensor in the wrong place or turned the wrong way, a channel on the wrong DOF, a
reversed polarity and a sensitivity entered wrong each leave a mark on the scores, and the marks
are different.

## What it reads

Pick a time history, alone or with the geometry to check, and choose Rigid Check. With no
geometry named it is the one the history is drawn on. The channels read are the history's
translations (accelerations, velocities or displacements, one quantity at a time) whose DOFs name
nodes of the geometry, each along its node's displacement coordinate system. A channel at a node
the geometry does not hold is left out and named. Records picked under the history in the tree
are the ones read.

Band from and Band to are the pass band, in Hz. The filter is the one Filter applies: a
Butterworth run forward and back, so nothing is shifted in time. The band has to lie below the
first elastic mode; a band that reaches into the modes checks the geometry against bending, which
no geometry gives back. With both left at zero the band is chosen the way Infer Geometry chooses
it (see [the band](geometry-from-motion.md#the-band) there): the singular values of the channels'
spectra are taken band by band, and the band read is the lowest run of bands in which six motions
stand clear of the rest, else one in which three translations do, else the lowest band. Band from
at zero with Band to set reads everything below Band to.

The filter rings at both ends of the record, more when the record holds much above the band, and
the ringing is not rigid motion. Eight periods of the narrower of the band's lower edge and its
width are left out of the scores at each end: one second at each end for 8 to 60 Hz. A record too
short to leave anything is refused. A chosen band whose lower edge would take more than a quarter
of the record to settle at each end is read without its lower edge, and the reading says so.

The singular values are drawn with the band read marked on them. Drag the band, or either of its
edges, to read another; the form's fields follow the drag. An edge let go is held at or above the
lowest edge the filter settles at in the record.

## The scores

Each channel is scored against the rigid motion of the other channels, read at it. The channel
itself is left out of the fit that predicts it. If it were left in, its own error would pull the
prediction toward itself, and a channel few others can speak for would score well whatever it
read.

- TRAC is (a·b)² / ((a·a)(b·b)) for the measured trace a and the predicted one b. It is 1 when
  the channel moves as a rigid body with the others. It does not see a gain or a reversed sign.
- sTRAC is (a·b) / (b·b), the factor on the prediction that fits the measurement: what the
  channel reads over what the others say it should. A TRAC near 1 with an sTRAC of 1.2 is a
  channel reading a fifth high, as with a sensitivity entered a fifth low. An sTRAC near -1 is a
  reversed polarity.
- Not given is the RMS of what the prediction leaves of the channel, over the channel's own RMS.
  TRAC is a squared score and moves little: a tenth of a channel's amplitude unexplained is a
  TRAC of 0.99.
- Level is how much rigid motion the channel is given, as a share of the channel given the most.
- Leverage is the share of its own prediction the channel would have supplied had it been left
  in. A channel with a leverage near 1 is predicted from little, and a note says so.

A channel is said to be off when its TRAC is under 0.9, when its sTRAC is more than 0.1 from 1,
or when more than a tenth of it is not given and it stands out from the other channels. It stands
out when what the others do not give of it, in the channels' own unit, is three times what the
fit leaves of the others. That second condition keeps noise from being called an error. With the
same noise on every channel, the quieter channels are less like what the others give them, and
none of them stands out from the rest.

One channel that is far off pulls the fit of all the others, a reversed one enough that channels
that read right are scored as wrong. So the fit is made again without a channel that stands out,
the worst first, while one does and seven are kept. A channel left out is scored against the fit
of those kept, and the table's In the fit column says which were kept. With only a channel or two
more than the motions they read, the channels cannot say which of them is off, and a note says
so.

## The reading

The reading is drawn as soon as Rigid Check is chosen, and again after each change to the form.
It shows the geometry with an arrow at each channel along the DOF it reads, colored by the score
Color by names. Not given is the default: a wrong gain, a reversed sign and content the rigid
motion does not give (a sensor turned or out of place, a mount that rattles) all raise it, while
sTRAC stays near 1 for the last of these and TRAC near 1 for the first two. The color scale is
the app's one scale, with the worst end bright: a channel that reads right is dark and the ones
to look at are yellow.

- Not given runs from 0 to the largest share not given under 100 %, and never less than 20 %. A
  reversed channel, 200 % not given, is yellow and does not stretch the scale.
- sTRAC is drawn as how far the channel's sTRAC is from 1, from 0 out to the
  farthest channel less than 1 away, and never less than 0.05. A reversed channel, 2 away, is
  yellow and does not stretch the scale.
- TRAC runs from 1 down to 0.

Click an arrow to draw that channel: its arrow is drawn longer, and the plot below the singular
values shows its measured trace over its prediction across the part scored. The scores follow as
a table, and picking a row of the table draws that channel too.

A channel with no score is drawn gray, and its note says why: it does not move in the band, it
holds a sample that is not a number, or no other channel reads the motion it reads. A channel
that the rigid motion gives less than a tenth of what it gives the strongest channel has its
scores in the table but is drawn gray and not judged by them. What such a channel reads is mostly
what the structure does besides its rigid motion, so it scores low without being wrong. A channel
across the only axis a table test shook is the usual case.

The summary gives the band, the stretch scored, how many channels were judged, how many of the
six rigid motions the sensors read, how much of the channels' mean square is rigid, and how much
of that rigid motion is rotation.

## What it cannot say

A sensor's position enters what its channels read only through the body's rotation. Where the
test hardly turns the structure, a sensor in the wrong place scores as well as one in the right
place. The Rotation row is the share of the rigid motion at the sensors that comes from rotation
about their middle, and under 1 % a note says the scores check how each sensor is turned and
what it reads, and little of where it is. A test on a table that only translates is such a test.

A geometry made from the same data (Infer Geometry) was fitted to give that data back, so it
scores well on it. When the data holds all six rigid motions that is a check of the fit. When it
holds fewer, as with three tests of one drive each, many different layouts give the same data
back, and good scores do not say the layout is the right one.

## From a script

```python
import hertzforge

project = hertzforge.Project.open('test.hforge')
check = project.rigid_body_check('Run 1', 'Test Geometry', band=(8.0, 60.0))
print(check.band, check.chosen)  # the band read, and whether it was the chosen one
for channel in check.channels:
    print(channel.dof, channel.trac, channel.strac, channel.off or channel.reason)
print(check.rotation, check.notes)
```

`check.comparison` holds each scored channel's measured trace and its prediction as a time
comparison, the object TRAC / Overlay makes, and `check.bands` the singular values band by band
the band was chosen on. With no `band` the chosen band is read; `band=(None, None)` reads the
history as it stands.
