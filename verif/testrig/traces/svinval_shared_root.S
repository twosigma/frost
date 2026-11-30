# Shared-root remap regression: test 33, seed 1885204601.
# Both ASIDs must be invalidated after updating their shared leaf PTE.
# The original only invalidated ASID 1, allowing ASID 2 to retain the old mapping.
.noshrink
.4byte 0x00000093
.4byte 0x00809093
.4byte 0x00008093
.4byte 0x00809093
.4byte 0x00008093
.4byte 0x00809093
.4byte 0x00008093
.4byte 0x00809093
.4byte 0x00008093
.4byte 0x00809093
.4byte 0x00008093
.4byte 0x00809093
.4byte 0x00108093
.4byte 0x00809093
.4byte 0x00008093
.4byte 0x00000113
.4byte 0x00811113
.4byte 0x00010113
.4byte 0x00811113
.4byte 0x00010113
.4byte 0x00811113
.4byte 0x00010113
.4byte 0x00811113
.4byte 0x00010113
.4byte 0x00811113
.4byte 0x00010113
.4byte 0x00811113
.4byte 0x00210113
.4byte 0x00811113
.4byte 0x00010113
.4byte 0x00000193
.4byte 0x00819193
.4byte 0x00018193
.4byte 0x00819193
.4byte 0x00018193
.4byte 0x00819193
.4byte 0x00018193
.4byte 0x00819193
.4byte 0x08018193
.4byte 0x00819193
.4byte 0x00218193
.4byte 0x00819193
.4byte 0x00018193
.4byte 0x00819193
.4byte 0x00018193
.4byte 0x00000213
.4byte 0x00821213
.4byte 0x00020213
.4byte 0x00821213
.4byte 0x00020213
.4byte 0x00821213
.4byte 0x00020213
.4byte 0x00821213
.4byte 0x00020213
.4byte 0x00821213
.4byte 0x00020213
.4byte 0x00821213
.4byte 0x01820213
.4byte 0x00821213
.4byte 0x00020213
.4byte 0x00000293
.4byte 0x00829293
.4byte 0x00028293
.4byte 0x00829293
.4byte 0x00028293
.4byte 0x00829293
.4byte 0x00028293
.4byte 0x00829293
.4byte 0x00028293
.4byte 0x00829293
.4byte 0x00028293
.4byte 0x00829293
.4byte 0x00828293
.4byte 0x00829293
.4byte 0x00028293
.4byte 0x00000313
.4byte 0x00831313
.4byte 0x00030313
.4byte 0x00831313
.4byte 0x00030313
.4byte 0x00831313
.4byte 0x00030313
.4byte 0x00831313
.4byte 0x00030313
.4byte 0x00831313
.4byte 0x01030313
.4byte 0x00831313
.4byte 0x00030313
.4byte 0x00831313
.4byte 0x00030313
.4byte 0x08000393
.4byte 0x00839393
.4byte 0x00038393
.4byte 0x00839393
.4byte 0x00038393
.4byte 0x00839393
.4byte 0x00038393
.4byte 0x00839393
.4byte 0x00038393
.4byte 0x00839393
.4byte 0x00038393
.4byte 0x00839393
.4byte 0x00038393
.4byte 0x00839393
.4byte 0x00038393
.4byte 0x00000413
.4byte 0x00841413
.4byte 0x00040413
.4byte 0x00841413
.4byte 0x00040413
.4byte 0x00841413
.4byte 0x00040413
.4byte 0x00841413
.4byte 0x08040413
.4byte 0x00841413
.4byte 0x00040413
.4byte 0x00841413
.4byte 0x00040413
.4byte 0x00841413
.4byte 0x00040413
.4byte 0x00000493
.4byte 0x00849493
.4byte 0x00048493
.4byte 0x00849493
.4byte 0x00048493
.4byte 0x00849493
.4byte 0x00048493
.4byte 0x00849493
.4byte 0x08048493
.4byte 0x00849493
.4byte 0x00048493
.4byte 0x00849493
.4byte 0x01048493
.4byte 0x00849493
.4byte 0x00048493
.4byte 0x00000513
.4byte 0x00851513
.4byte 0x00050513
.4byte 0x00851513
.4byte 0x00050513
.4byte 0x00851513
.4byte 0x00050513
.4byte 0x00851513
.4byte 0x08050513
.4byte 0x00851513
.4byte 0x00050513
.4byte 0x00851513
.4byte 0x03050513
.4byte 0x00851513
.4byte 0x00050513
.4byte 0x00000593
.4byte 0x00859593
.4byte 0x00058593
.4byte 0x00859593
.4byte 0x00058593
.4byte 0x00859593
.4byte 0x00058593
.4byte 0x00859593
.4byte 0x08058593
.4byte 0x00859593
.4byte 0x00158593
.4byte 0x00859593
.4byte 0x02058593
.4byte 0x00859593
.4byte 0x00058593
.4byte 0x08000613
.4byte 0x00861613
.4byte 0x00060613
.4byte 0x00861613
.4byte 0x01060613
.4byte 0x00861613
.4byte 0x00060613
.4byte 0x00861613
.4byte 0x00060613
.4byte 0x00861613
.4byte 0x00860613
.4byte 0x00861613
.4byte 0x00060613
.4byte 0x00861613
.4byte 0x01060613
.4byte 0x08000693
.4byte 0x00869693
.4byte 0x00068693
.4byte 0x00869693
.4byte 0x02068693
.4byte 0x00869693
.4byte 0x00068693
.4byte 0x00869693
.4byte 0x00068693
.4byte 0x00869693
.4byte 0x00868693
.4byte 0x00869693
.4byte 0x00068693
.4byte 0x00869693
.4byte 0x01068693
.4byte 0x00000713
.4byte 0x00871713
.4byte 0x00070713
.4byte 0x00871713
.4byte 0x00070713
.4byte 0x00871713
.4byte 0x00070713
.4byte 0x00871713
.4byte 0x00070713
.4byte 0x00871713
.4byte 0x00070713
.4byte 0x00871713
.4byte 0x00070713
.4byte 0x00871713
.4byte 0x00170713
.4byte 0x00000793
.4byte 0x00879793
.4byte 0x00078793
.4byte 0x00879793
.4byte 0x00078793
.4byte 0x00879793
.4byte 0x00078793
.4byte 0x00879793
.4byte 0x00078793
.4byte 0x00879793
.4byte 0x00078793
.4byte 0x00879793
.4byte 0x00078793
.4byte 0x00879793
.4byte 0x00278793
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x08080813
.4byte 0x00881813
.4byte 0x00180813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x0cf88893
.4byte 0x01183023
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x04488893
.4byte 0x00889893
.4byte 0x00188893
.4byte 0x01183823
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x08080813
.4byte 0x00881813
.4byte 0x00180813
.4byte 0x00881813
.4byte 0x01080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x04888893
.4byte 0x00889893
.4byte 0x00188893
.4byte 0x01183023
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x0cf88893
.4byte 0x0115b023
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00488893
.4byte 0x00889893
.4byte 0x0ef88893
.4byte 0x0115b423
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00c88893
.4byte 0x00889893
.4byte 0x0c788893
.4byte 0x0115bc23
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x04888893
.4byte 0x00889893
.4byte 0x0c788893
.4byte 0x0915b823
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x08088893
.4byte 0x00889893
.4byte 0x0df88893
.4byte 0x1115b023
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x08488893
.4byte 0x00889893
.4byte 0x0df88893
.4byte 0x1115b423
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x08888893
.4byte 0x00889893
.4byte 0x0df88893
.4byte 0x1115b823
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x02088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x08c88893
.4byte 0x00889893
.4byte 0x0df88893
.4byte 0x1115bc23
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x08080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x0c800893
.4byte 0x00889893
.4byte 0x0fc88893
.4byte 0x00889893
.4byte 0x0f188893
.4byte 0x00889893
.4byte 0x0fd88893
.4byte 0x00889893
.4byte 0x04d88893
.4byte 0x00889893
.4byte 0x00e88893
.4byte 0x00889893
.4byte 0x00e88893
.4byte 0x00889893
.4byte 0x0eb88893
.4byte 0x01183023
.4byte 0x00f00893
.4byte 0x00889893
.4byte 0x03388893
.4byte 0x00889893
.4byte 0x03e88893
.4byte 0x00889893
.4byte 0x02f88893
.4byte 0x00889893
.4byte 0x02388893
.4byte 0x00889893
.4byte 0x0c788893
.4byte 0x00889893
.4byte 0x03b88893
.4byte 0x00889893
.4byte 0x03688893
.4byte 0x01183423
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x08080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x01080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x0e600893
.4byte 0x00889893
.4byte 0x04688893
.4byte 0x00889893
.4byte 0x05588893
.4byte 0x00889893
.4byte 0x0bd88893
.4byte 0x00889893
.4byte 0x0e988893
.4byte 0x00889893
.4byte 0x01088893
.4byte 0x00889893
.4byte 0x0bb88893
.4byte 0x00889893
.4byte 0x00b88893
.4byte 0x01183023
.4byte 0x08000893
.4byte 0x00889893
.4byte 0x0cb88893
.4byte 0x00889893
.4byte 0x00288893
.4byte 0x00889893
.4byte 0x04988893
.4byte 0x00889893
.4byte 0x04c88893
.4byte 0x00889893
.4byte 0x00988893
.4byte 0x00889893
.4byte 0x0af88893
.4byte 0x00889893
.4byte 0x0b788893
.4byte 0x01183423
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x08080813
.4byte 0x00881813
.4byte 0x00280813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x01f00893
.4byte 0x00889893
.4byte 0x00d88893
.4byte 0x00889893
.4byte 0x00b88893
.4byte 0x00889893
.4byte 0x0fd88893
.4byte 0x00889893
.4byte 0x0f288893
.4byte 0x00889893
.4byte 0x0a788893
.4byte 0x00889893
.4byte 0x01188893
.4byte 0x00889893
.4byte 0x09988893
.4byte 0x01183023
.4byte 0x00f00893
.4byte 0x00889893
.4byte 0x09e88893
.4byte 0x00889893
.4byte 0x01e88893
.4byte 0x00889893
.4byte 0x02288893
.4byte 0x00889893
.4byte 0x0d588893
.4byte 0x00889893
.4byte 0x03a88893
.4byte 0x00889893
.4byte 0x05388893
.4byte 0x00889893
.4byte 0x06f88893
.4byte 0x01183423
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x08080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x03080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x04300893
.4byte 0x00889893
.4byte 0x0c788893
.4byte 0x00889893
.4byte 0x0ae88893
.4byte 0x00889893
.4byte 0x06d88893
.4byte 0x00889893
.4byte 0x0f588893
.4byte 0x00889893
.4byte 0x02388893
.4byte 0x00889893
.4byte 0x07488893
.4byte 0x00889893
.4byte 0x0af88893
.4byte 0x01183023
.4byte 0x07c00893
.4byte 0x00889893
.4byte 0x05988893
.4byte 0x00889893
.4byte 0x0a588893
.4byte 0x00889893
.4byte 0x05988893
.4byte 0x00889893
.4byte 0x00e88893
.4byte 0x00889893
.4byte 0x0d788893
.4byte 0x00889893
.4byte 0x0c988893
.4byte 0x00889893
.4byte 0x0eb88893
.4byte 0x01183423
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x08080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x04080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x01c00893
.4byte 0x00889893
.4byte 0x02288893
.4byte 0x00889893
.4byte 0x09588893
.4byte 0x00889893
.4byte 0x0fb88893
.4byte 0x00889893
.4byte 0x0a888893
.4byte 0x00889893
.4byte 0x0b088893
.4byte 0x00889893
.4byte 0x02e88893
.4byte 0x00889893
.4byte 0x02788893
.4byte 0x01183023
.4byte 0x0c200893
.4byte 0x00889893
.4byte 0x05088893
.4byte 0x00889893
.4byte 0x07d88893
.4byte 0x00889893
.4byte 0x01a88893
.4byte 0x00889893
.4byte 0x08d88893
.4byte 0x00889893
.4byte 0x0de88893
.4byte 0x00889893
.4byte 0x0e288893
.4byte 0x00889893
.4byte 0x0e088893
.4byte 0x01183423
.4byte 0x30509073
.4byte 0x10511073
.4byte 0x30a39073
.4byte 0x30615073
.4byte 0x0ff00893
.4byte 0x00889893
.4byte 0x0ff88893
.4byte 0x00889893
.4byte 0x0ff88893
.4byte 0x00889893
.4byte 0x0ff88893
.4byte 0x00889893
.4byte 0x0ff88893
.4byte 0x00889893
.4byte 0x0ff88893
.4byte 0x00889893
.4byte 0x0ff88893
.4byte 0x00889893
.4byte 0x0ff88893
.4byte 0x14d89073
.4byte 0x30201073
.4byte 0x18061073
.4byte 0x12000073
.4byte 0x00000813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00080813
.4byte 0x00881813
.4byte 0x00180813
.4byte 0x00881813
.4byte 0x0ff80813
.4byte 0x00000893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x05a88893
.4byte 0x00889893
.4byte 0x00088893
.4byte 0x00889893
.4byte 0x00188893
.4byte 0x07f00913
.4byte 0x00891913
.4byte 0x0ff90913
.4byte 0x00891913
.4byte 0x00090913
.4byte 0x00891913
.4byte 0x00090913
.4byte 0x00891913
.4byte 0x08090913
.4byte 0x00891913
.4byte 0x00090913
.4byte 0x00891913
.4byte 0x00090913
.4byte 0x00891913
.4byte 0x00090913
.4byte 0x00000993
.4byte 0x00899993
.4byte 0x00198993
.4byte 0x00899993
.4byte 0x08098993
.4byte 0x00899993
.4byte 0x00098993
.4byte 0x00899993
.4byte 0x00098993
.4byte 0x00899993
.4byte 0x00098993
.4byte 0x00899993
.4byte 0x00098993
.4byte 0x00899993
.4byte 0x00098993
.4byte 0x0ff00a13
.4byte 0x008a1a13
.4byte 0x0ffa0a13
.4byte 0x008a1a13
.4byte 0x0ffa0a13
.4byte 0x008a1a13
.4byte 0x0ffa0a13
.4byte 0x008a1a13
.4byte 0x0ffa0a13
.4byte 0x008a1a13
.4byte 0x0ffa0a13
.4byte 0x008a1a13
.4byte 0x0ffa0a13
.4byte 0x008a1a13
.4byte 0x0ffa0a13
.4byte 0x0ff00a93
.4byte 0x008a9a93
.4byte 0x0ffa8a93
.4byte 0x008a9a93
.4byte 0x0ffa8a93
.4byte 0x008a9a93
.4byte 0x0c0a8a93
.4byte 0x008a9a93
.4byte 0x000a8a93
.4byte 0x008a9a93
.4byte 0x000a8a93
.4byte 0x008a9a93
.4byte 0x000a8a93
.4byte 0x008a9a93
.4byte 0x000a8a93
.4byte 0x00000b13
.4byte 0x008b1b13
.4byte 0x000b0b13
.4byte 0x008b1b13
.4byte 0x000b0b13
.4byte 0x008b1b13
.4byte 0x000b0b13
.4byte 0x008b1b13
.4byte 0x080b0b13
.4byte 0x008b1b13
.4byte 0x000b0b13
.4byte 0x008b1b13
.4byte 0x03fb0b13
.4byte 0x008b1b13
.4byte 0x0f8b0b13
.4byte 0x00000b93
.4byte 0x008b9b93
.4byte 0x000b8b93
.4byte 0x008b9b93
.4byte 0x000b8b93
.4byte 0x008b9b93
.4byte 0x000b8b93
.4byte 0x008b9b93
.4byte 0x000b8b93
.4byte 0x008b9b93
.4byte 0x000b8b93
.4byte 0x008b9b93
.4byte 0x000b8b93
.4byte 0x008b9b93
.4byte 0x000b8b93
.4byte 0x0d800c13
.4byte 0x008c1c13
.4byte 0x0b1c0c13
.4byte 0x008c1c13
.4byte 0x04dc0c13
.4byte 0x008c1c13
.4byte 0x08fc0c13
.4byte 0x008c1c13
.4byte 0x089c0c13
.4byte 0x008c1c13
.4byte 0x03ac0c13
.4byte 0x008c1c13
.4byte 0x074c0c13
.4byte 0x008c1c13
.4byte 0x003c0c13
.4byte 0x0b400c93
.4byte 0x008c9c93
.4byte 0x02cc8c93
.4byte 0x008c9c93
.4byte 0x03ac8c93
.4byte 0x008c9c93
.4byte 0x074c8c93
.4byte 0x008c9c93
.4byte 0x056c8c93
.4byte 0x008c9c93
.4byte 0x0b3c8c93
.4byte 0x008c9c93
.4byte 0x078c8c93
.4byte 0x008c9c93
.4byte 0x0a3c8c93
.4byte 0x03100d13
.4byte 0x008d1d13
.4byte 0x08bd0d13
.4byte 0x008d1d13
.4byte 0x0afd0d13
.4byte 0x008d1d13
.4byte 0x004d0d13
.4byte 0x008d1d13
.4byte 0x02ad0d13
.4byte 0x008d1d13
.4byte 0x0e4d0d13
.4byte 0x008d1d13
.4byte 0x0e8d0d13
.4byte 0x008d1d13
.4byte 0x0d4d0d13
.4byte 0x0f900d93
.4byte 0x008d9d93
.4byte 0x09cd8d93
.4byte 0x008d9d93
.4byte 0x01bd8d93
.4byte 0x008d9d93
.4byte 0x06fd8d93
.4byte 0x008d9d93
.4byte 0x0c1d8d93
.4byte 0x008d9d93
.4byte 0x024d8d93
.4byte 0x008d9d93
.4byte 0x02fd8d93
.4byte 0x008d9d93
.4byte 0x0f4d8d93
.4byte 0x04400e13
.4byte 0x008e1e13
.4byte 0x06de0e13
.4byte 0x008e1e13
.4byte 0x0cae0e13
.4byte 0x008e1e13
.4byte 0x0e1e0e13
.4byte 0x008e1e13
.4byte 0x0fde0e13
.4byte 0x008e1e13
.4byte 0x031e0e13
.4byte 0x008e1e13
.4byte 0x094e0e13
.4byte 0x008e1e13
.4byte 0x091e0e13
.4byte 0x0f600e93
.4byte 0x008e9e93
.4byte 0x002e8e93
.4byte 0x008e9e93
.4byte 0x078e8e93
.4byte 0x008e9e93
.4byte 0x0f1e8e93
.4byte 0x008e9e93
.4byte 0x0d4e8e93
.4byte 0x008e9e93
.4byte 0x01de8e93
.4byte 0x008e9e93
.4byte 0x042e8e93
.4byte 0x008e9e93
.4byte 0x063e8e93
.4byte 0x04e00f13
.4byte 0x008f1f13
.4byte 0x022f0f13
.4byte 0x008f1f13
.4byte 0x073f0f13
.4byte 0x008f1f13
.4byte 0x065f0f13
.4byte 0x008f1f13
.4byte 0x059f0f13
.4byte 0x008f1f13
.4byte 0x0caf0f13
.4byte 0x008f1f13
.4byte 0x08df0f13
.4byte 0x008f1f13
.4byte 0x06af0f13
.4byte 0x0c400f93
.4byte 0x008f9f93
.4byte 0x0c5f8f93
.4byte 0x008f9f93
.4byte 0x07df8f93
.4byte 0x008f9f93
.4byte 0x034f8f93
.4byte 0x008f9f93
.4byte 0x019f8f93
.4byte 0x008f9f93
.4byte 0x0c1f8f93
.4byte 0x008f9f93
.4byte 0x032f8f93
.4byte 0x008f9f93
.4byte 0x059f8f93
.4byte 0x18110073 # illegal sfence.inval.ir rs1!=0 (M)
.4byte 0x34202873 # csrr mcause
.4byte 0x34302e73 # csrr mtval
.4byte 0x14d02df3 # csrr stimecmp (M,stce=1,tm=1)
.4byte 0x14d45b73 # csrrwi stimecmp, 8 (M,stce=1,tm=1)
.4byte 0x10000e93 # li medeleg ecall_u
.4byte 0x302e9073 # csrw medeleg (ecall_u)
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x34119073 # csrw mepc, u_va
.4byte 0x30200073 # mret -> U
.4byte 0x00000073 # U ecall -> S/M
.4byte 0x18000073 # first insn after U->S trap: sfence.w.inval
.4byte 0x14dc6cf3 # csrrsi stimecmp, 24 (S,stce=1,tm=1)
.4byte 0x14d06ef3 # csrrsi stimecmp, 0 (S,stce=1,tm=1)
.4byte 0x00000073 # ecall -> M
.4byte 0x30032073 # set TVM=1
.4byte 0x18061073 # csrw satp (asid=1)
.4byte 0x00400a93 # li medeleg illegal
.4byte 0x302a9073 # csrw medeleg (illegal)
.4byte 0x30a01073 # menvcfg STCE=0
.4byte 0x30605073 # mcounteren TM=0
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x3002a073 # csrs mstatus, MPP_S
.4byte 0x34109073 # csrw mepc, 0x100
.4byte 0x30200073 # mret -> S
.4byte 0x67b08073 # illegal hinval.gvma (S)
.4byte 0x14202973 # csrr scause
.4byte 0x14302ff3 # csrr stval
.4byte 0x0004b803 # ld x16, 0(x9)
.4byte 0x00000073 # ecall -> M
.4byte 0x10000893 # li medeleg ecall_u
.4byte 0x30289073 # csrw medeleg (ecall_u)
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x34119073 # csrw mepc, u_va
.4byte 0x30200073 # mret -> U
.4byte 0x00000073 # U ecall -> S/M
.4byte 0x18100073 # first insn after U->S trap: sfence.inval.ir
.4byte 0x18100073 # sfence.inval.ir (S,tvm=1)
.4byte 0x176d8073 # sinval.vma x27, x22 (S,tvm=1)
.4byte 0x34202df3 # csrr mcause
.4byte 0x34302bf3 # csrr mtval
.4byte 0x01f53423 # sd x31, 8(x10)
.4byte 0x85f7cbf3 # mop -> x23
.4byte 0x16000073 # sinval.vma x0, x0
.4byte 0x00000f13 # li64 pte
.4byte 0x008f1f13 # li64 pte
.4byte 0x000f0f13 # li64 pte
.4byte 0x008f1f13 # li64 pte
.4byte 0x000f0f13 # li64 pte
.4byte 0x008f1f13 # li64 pte
.4byte 0x000f0f13 # li64 pte
.4byte 0x008f1f13 # li64 pte
.4byte 0x020f0f13 # li64 pte
.4byte 0x008f1f13 # li64 pte
.4byte 0x000f0f13 # li64 pte
.4byte 0x008f1f13 # li64 pte
.4byte 0x010f0f13 # li64 pte
.4byte 0x008f1f13 # li64 pte
.4byte 0x0c7f0f13 # li64 pte
.4byte 0x01e5bc23 # sd new l0[3] pte
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e00073 # sinval.vma x0, x14 (remap)
.4byte 0x16f00073 # sinval.vma x0, x15 (shared root)
.4byte 0x16000073 # sinval.vma extra
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x30032073 # set TVM=1
.4byte 0x18069073 # csrw satp (asid=2)
.4byte 0x30201073 # csrw medeleg, 0
.4byte 0x30a39073 # menvcfg STCE=1
.4byte 0x30615073 # mcounteren TM=1
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x3002a073 # csrs mstatus, MPP_S
.4byte 0x34109073 # csrw mepc, 0x100
.4byte 0x30200073 # mret -> S
.4byte 0x00853b83 # ld x23, 8(x10)
.4byte 0x0104b423 # sd x16, 8(x9)
.4byte 0x63138073 # illegal hfence.gvma (S)
.4byte 0x34202973 # csrr mcause
.4byte 0x34302cf3 # csrr mtval
.4byte 0x14de5af3 # csrrwi stimecmp, 28 (M,stce=1,tm=1)
.4byte 0x16f906f3 # illegal sinval.vma rd!=0 (M)
.4byte 0x34202b73 # csrr mcause
.4byte 0x343029f3 # csrr mtval
.4byte 0x26400073 # illegal hinval.vvma (M)
.4byte 0x34202b73 # csrr mcause
.4byte 0x34302973 # csrr mtval
.4byte 0x14d06a73 # csrrsi stimecmp, 0 (M,stce=1,tm=1)
.4byte 0x16000073 # sinval.vma x0, x0 (M,tvm=1)
.4byte 0x10000893 # li medeleg ecall_u
.4byte 0x30289073 # csrw medeleg (ecall_u)
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x34119073 # csrw mepc, u_va
.4byte 0x30200073 # mret -> U
.4byte 0x00000073 # U ecall -> S/M
.4byte 0x18100073 # first insn after U->S trap: sfence.inval.ir
.4byte 0x00053b83 # ld x23, 0(x10)
.4byte 0x01f4b023 # sd x31, 0(x9)
.4byte 0x0154b023 # sd x21, 0(x9)
.4byte 0x00000073 # ecall -> M
.4byte 0x30032073 # set TVM=1
.4byte 0x18069073 # csrw satp (asid=2)
.4byte 0x00400f93 # li medeleg illegal
.4byte 0x302f9073 # csrw medeleg (illegal)
.4byte 0x30a39073 # menvcfg STCE=1
.4byte 0x30615073 # mcounteren TM=1
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x34119073 # csrw mepc, u_va
.4byte 0x30200073 # mret -> U
.4byte 0x00000073 # ecall -> M
.4byte 0x30033073 # set TVM=0
.4byte 0x18069073 # csrw satp (asid=2)
.4byte 0x00400f13 # li medeleg illegal
.4byte 0x302f1073 # csrw medeleg (illegal)
.4byte 0x30a01073 # menvcfg STCE=0
.4byte 0x30615073 # mcounteren TM=1
.4byte 0x18100073 # sfence.inval.ir (M,tvm=0)
.4byte 0x14d06ef3 # csrrsi stimecmp, 0 (M,stce=0,tm=1)
.4byte 0x30033073 # set TVM=0
.4byte 0x18061073 # csrw satp (asid=1)
.4byte 0x00400e13 # li medeleg illegal
.4byte 0x302e1073 # csrw medeleg (illegal)
.4byte 0x30a39073 # menvcfg STCE=1
.4byte 0x30615073 # mcounteren TM=1
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x3002a073 # csrs mstatus, MPP_S
.4byte 0x34109073 # csrw mepc, 0x100
.4byte 0x30200073 # mret -> S
.4byte 0x17c00073 # sinval.vma x0, x28 (S,tvm=0)
.4byte 0x00000d93 # li64 pte
.4byte 0x008d9d93 # li64 pte
.4byte 0x000d8d93 # li64 pte
.4byte 0x008d9d93 # li64 pte
.4byte 0x000d8d93 # li64 pte
.4byte 0x008d9d93 # li64 pte
.4byte 0x000d8d93 # li64 pte
.4byte 0x008d9d93 # li64 pte
.4byte 0x020d8d93 # li64 pte
.4byte 0x008d9d93 # li64 pte
.4byte 0x000d8d93 # li64 pte
.4byte 0x008d9d93 # li64 pte
.4byte 0x00cd8d93 # li64 pte
.4byte 0x008d9d93 # li64 pte
.4byte 0x0c7d8d93 # li64 pte
.4byte 0x01b5bc23 # sd new l0[3] pte
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e00073 # sinval.vma x0, x14 (remap)
.4byte 0x16f00073 # sinval.vma x0, x15 (shared root)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053a83 # ld remapped VA 0x8000_3000
.4byte 0x00000073 # ecall -> M
.4byte 0x30201073 # csrw medeleg, 0
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x34119073 # csrw mepc, u_va
.4byte 0x30200073 # mret -> U
.4byte 0x00000073 # U ecall -> S/M
.4byte 0x18100073 # first insn after U->M trap: sfence.inval.ir
.4byte 0x16e00073 # sinval.vma x0, x14 (M,tvm=0)
.4byte 0x175d0e73 # illegal sinval.vma rd!=0 (M)
.4byte 0x342028f3 # csrr mcause
.4byte 0x34302b73 # csrr mtval
.4byte 0x30033073 # set TVM=0
.4byte 0x18001073 # csrw satp (asid=0)
.4byte 0x00400b93 # li medeleg illegal
.4byte 0x302b9073 # csrw medeleg (illegal)
.4byte 0x30a01073 # menvcfg STCE=0
.4byte 0x30615073 # mcounteren TM=1
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x3002a073 # csrs mstatus, MPP_S
.4byte 0x34109073 # csrw mepc, 0x100
.4byte 0x30200073 # mret -> S
.4byte 0x00853d03 # ld x26, 8(x10)
.4byte 0x160f0073 # sinval.vma x30, x0 (S,tvm=0)
.4byte 0x17500073 # sinval.vma x0, x21 (S,tvm=0)
.4byte 0x00000073 # ecall -> M
.4byte 0x30032073 # set TVM=1
.4byte 0x18069073 # csrw satp (asid=2)
.4byte 0x00400f13 # li medeleg illegal
.4byte 0x302f1073 # csrw medeleg (illegal)
.4byte 0x30a01073 # menvcfg STCE=0
.4byte 0x30605073 # mcounteren TM=0
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x34119073 # csrw mepc, u_va
.4byte 0x30200073 # mret -> U
.4byte 0x160a0073 # sinval.vma x20, x0 (U,tvm=1)
.4byte 0x14202b73 # csrr scause
.4byte 0x14302873 # csrr stval
.4byte 0x23e18073 # illegal hfence.vvma (S)
.4byte 0x14202b73 # csrr scause
.4byte 0x14302e73 # csrr stval
.4byte 0x178a8073 # sinval.vma x21, x24 (S,tvm=1)
.4byte 0x14202f73 # csrr scause
.4byte 0x143029f3 # csrr stval
.4byte 0x00843c03 # ld x24, 8(x8)
.4byte 0x160a0073 # sinval.vma x20, x0 (S,tvm=1)
.4byte 0x14202df3 # csrr scause
.4byte 0x143028f3 # csrr stval
.4byte 0x00853b03 # ld x22, 8(x10)
.4byte 0x0184b023 # sd x24, 0(x9)
.4byte 0x14d02df3 # csrr stimecmp (S,stce=0,tm=0)
.4byte 0x14202ef3 # csrr scause
.4byte 0x14302ef3 # csrr stval
.4byte 0x18000073 # sfence.w.inval (S,tvm=1)
